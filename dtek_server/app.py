"""HTTP API (standard library only).

GET /api/lookup?address=Дніпро, Калинова, 116[&provider=dtek|cek] → group, current state, schedule (JSON)
GET /api/health                                → is the browser up, when the page was last loaded
POST /api/subscribe {"token", "address"[, "provider"]} → push notifications for this address (same JSON as lookup)
DELETE /api/subscribe {"token"}                → stop them
GET /api/version                               → {"version_code", "version_name"} of the Android app on the server
GET /api/apk                                   → the Android app itself (DTEK.apk)

provider: "dtek" (default; dtek-dnem.com.ua through a browser) or "cek" (cek.dp.ua, plain HTTP).

No API key: each client IP is rate limited instead (limits.py); over the limit → 429 with Retry-After.
Behind Caddy (HTTPS on 443) the client IP comes from X-Forwarded-For; requests straight to port 8080 (old app
versions) are counted once a day in the journal."""

import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import cek
from .address import AddressError
from .limits import LOCAL, DirectStats, RateLimiter, app_version, client_ip
from .push import PROVIDERS, TELEGRAM_VERSION, TG_PREFIX, poll_forever, token_kind
from .site import BudgetExceeded, SiteError

MAX_ADDRESS_LEN = 200
MAX_TOKEN_LEN = 4096  # FCM tokens are ~160 chars
MAX_BODY = 8192
MAX_SUBSCRIPTIONS = 1000  # all devices together: a stranger can't fill the server with junk tokens
TG_TOKEN = re.compile(r"tg:-?\d{1,20}")  # chat ids are integers (negative for groups)
# Android app releases: DTEK.apk + version.json (written by client\android\build.ps1)
DEFAULT_APK_DIR = Path(os.environ.get("DTEK_APK_DIR") or Path(__file__).resolve().parent.parent / "apk")


def read_version(apk_dir):
    """version.json next to DTEK.apk → {"version_code", "version_name"}, or None if no valid release is there.
    Read on every request: a new release is just two copied files, no restart."""
    try:
        info = json.loads((apk_dir / "version.json").read_text(encoding="utf-8-sig"))
        code, name = info["version_code"], info["version_name"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(code, int) or isinstance(code, bool) or not isinstance(name, str) or not (apk_dir / "DTEK.apk").is_file():
        return None
    return {"version_code": code, "version_name": name}


def make_handler(site, store=None, cek_lookup=cek.lookup, apk_dir=DEFAULT_APK_DIR, limiter=None, stats=None,
                 max_subscriptions=MAX_SUBSCRIPTIONS, token_valid=None):
    """token_valid(token) → False for a token FCM rejects (push.Fcm.valid); None — don't check."""
    limiter = limiter or RateLimiter()
    # the server-wide DTEK budget counts requests that really go to the site, not answers from Site's cache
    lookups = {"dtek": lambda address: site.lookup(address, lambda: limiter.check_server("dtek")), "cek": cek_lookup}
    stats = stats or DirectStats()
    apk_dir = Path(apk_dir)
    no_release = {"error": "Застосунок ще не викладено на сервер", "error_kind": "request"}
    full_logged = [-3600.0]  # time.monotonic() of the last "subscription ceiling reached" line

    class Handler(BaseHTTPRequestHandler):
        server_version = "dtek-server/1.0"
        # a silent connection (scanner, dead phone) frees its thread after 30 s; a slow lookup is not affected:
        # the socket is idle while the browser works, and the timeout counts only waiting on the socket itself
        timeout = 30

        def _send(self, status, payload, headers=None):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _too_many(self, wait):
            self._send(429, {"error": f"Забагато запитів. Спробуйте через {wait} с", "error_kind": "rate"},
                       {"Retry-After": str(wait)})

        def _admit(self):
            """Count the request for the 8080 statistics and apply the rate limit; False after a 429 was sent."""
            path, peer = urlsplit(self.path).path, self.client_address[0]
            forwarded = self.headers.get("X-Forwarded-For")
            # the Telegram bot (same machine) sends no X-Forwarded-For, or "tg-<chat_id>" for lookups
            source = ("direct" if peer not in LOCAL else
                      "bot" if not forwarded or forwarded.startswith("tg-") else "proxy")
            stats.add(source, path, app_version(self.headers))
            if self._from_bot():  # the bot's own subscribe/check calls share one IP; the "dtek" budget still applies
                return True
            wait = limiter.check(client_ip(peer, forwarded), path)
            if wait:
                self._too_many(wait)
                return False
            return True

        def _not_found(self):
            self._send(404, {"error": "Невідомий шлях", "error_kind": "not_found"})

        def _lookup(self, address, provider):
            """Lookup result, or None after an error response was sent."""
            address = (address or "").strip() if isinstance(address, str) else ""
            if not address or len(address) > MAX_ADDRESS_LEN:
                return self._send(400, {"error": f"Параметр address обов'язковий, до {MAX_ADDRESS_LEN} символів",
                                        "error_kind": "address"})
            provider = provider or "dtek"
            if provider not in PROVIDERS:
                return self._send(400, {"error": f"Параметр provider: {' або '.join(PROVIDERS)}", "error_kind": "request"})
            started = time.monotonic()
            try:
                result = lookups[provider](address)
            except BudgetExceeded as e:
                return self._too_many(e.wait)
            except AddressError as e:  # fix the address; retrying won't help
                return self._send(400, {"error": str(e), "error_kind": "address"})
            except cek.CekError as e:  # kind "address": e.g. the house is on the DTEK schedule
                return self._send(400 if e.kind == "address" else 503, {"error": str(e), "error_kind": e.kind})
            except SiteError as e:  # site/browser/anti-bot; retry later
                return self._send(503, {"error": str(e), "error_kind": "site"})
            except TimeoutError:
                return self._send(504, {"error": f"Сайт {PROVIDERS[provider]} не відповів вчасно", "error_kind": "site"})
            result["provider"] = provider
            result["elapsed_s"] = round(time.monotonic() - started, 2)
            return result

        def _subscription_request(self):
            """JSON body with a valid token, or None after an error response was sent."""
            if store is None or urlsplit(self.path).path != "/api/subscribe":
                return self._not_found()
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if 0 < length <= MAX_BODY else None
            except ValueError:
                body = None
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not 0 < len(token) <= MAX_TOKEN_LEN:
                return self._send(400, {"error": f'Потрібне тіло JSON з полем "token" (до {MAX_TOKEN_LEN} символів)',
                                        "error_kind": "request"})
            # "tg:<chat_id>" only from the bot itself: straight from this machine, not through Caddy — else anyone
            # could subscribe (or unsubscribe) someone else's chat
            if token.startswith(TG_PREFIX) and not (self._from_bot() and TG_TOKEN.fullmatch(token)):
                return self._send(400, {"error": "Недопустимий token", "error_kind": "request"})
            return body

        def _from_bot(self):
            """Local and not via Caddy (Caddy always adds X-Forwarded-For with a real IP)."""
            return self.client_address[0] in LOCAL and not self.headers.get("X-Forwarded-For")

        def do_GET(self):
            if not self._admit():
                return
            url = urlsplit(self.path)
            if url.path == "/api/health":
                return self._send(200, {"ok": True, **site.status()})
            if url.path == "/api/version":
                version = read_version(apk_dir)
                return self._send(200, version) if version else self._send(404, no_release)
            if url.path == "/api/apk":
                try:
                    data = (apk_dir / "DTEK.apk").read_bytes()  # ~2 MB: whole file is fine
                except OSError:
                    return self._send(404, no_release)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", 'attachment; filename="DTEK.apk"')
                self.end_headers()
                for i in range(0, len(data), 65536):  # timeout is per sendall: chunks let a slow phone finish
                    self.wfile.write(data[i:i + 65536])
                return
            if url.path == "/api/subscribe":  # the bot checks its chat: reads the db only, no site lookup
                token = (parse_qs(url.query).get("token") or [""])[0]
                # only the bot (this machine, not via Caddy) and only "tg:" — else anyone could read a chat's address
                if store is None or not (self._from_bot() and TG_TOKEN.fullmatch(token)):
                    return self._not_found()
                provider, address = store.get(token) or (None, None)
                return self._send(200, {"subscribed": address is not None, "address": address, "provider": provider})
            if url.path != "/api/lookup":
                return self._not_found()
            query = parse_qs(url.query)
            result = self._lookup((query.get("address") or [""])[0], (query.get("provider") or [""])[0])
            if result:
                self._send(200, result)

        def do_POST(self):
            if not self._admit() or not (body := self._subscription_request()):
                return
            # A new subscription over the ceiling, or with a token FCM rejects, is not stored (each costs a poll), but
            # the app still gets its schedule: it reads it from this very answer. FCM unreachable → None → store.
            known = store.has(body["token"])
            full = not known and store.count() >= max_subscriptions
            if full and time.monotonic() - full_logged[0] > 3600:  # one journal line an hour, not per request
                full_logged[0] = time.monotonic()
                print(f"dtek-server: досягнуто ліміт підписок ({max_subscriptions}), нові не зберігаються", flush=True)
            save = known or (not full and (not token_valid or token_valid(body["token"]) is not False))
            provider = body.get("provider") or "dtek"  # old clients send no provider
            result = self._lookup(body.get("address"), provider if isinstance(provider, str) else "?")
            if result:
                if save:
                    version = TELEGRAM_VERSION if body["token"].startswith(TG_PREFIX) else app_version(self.headers)
                    store.add(body["token"], result, result["provider"], version)
                self._send(200, result)

        def do_DELETE(self):
            if self._admit() and (body := self._subscription_request()):
                removed = store.remove(body["token"])
                print(f"dtek-server: DELETE підписки ({token_kind(body['token'])}): removed={removed}", flush=True)
                self._send(200, {"ok": True, "removed": removed})

        def log_message(self, fmt, *args):  # one short line per request, no query string (addresses are personal data)
            # a garbled request (scanners, TLS to the HTTP port) is rejected before command/path are parsed
            print(f"{self.log_date_time_string()} {getattr(self, 'command', None) or '-'} "
                  f"{urlsplit(getattr(self, 'path', '') or '').path} -> {args[1] if len(args) > 1 else ''}", flush=True)

    return Handler


def serve(site, host, port, store=None, sender=None, poll_interval=300, max_subscriptions=MAX_SUBSCRIPTIONS):
    # Load the page in the background so the first request doesn't wait 5–10 s for the browser.
    threading.Thread(target=lambda: _warm_up(site), daemon=True).start()
    if store and sender:
        threading.Thread(target=poll_forever, args=(site, store, sender, poll_interval), daemon=True).start()
    httpd = ThreadingHTTPServer((host, port), make_handler(site, store, max_subscriptions=max_subscriptions,
                                                           token_valid=getattr(sender, "valid", None)))
    print(f"dtek-server: http://{host}:{port}/api/lookup?address=... (Ctrl+C — зупинити)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def _warm_up(site):
    try:
        site.call(site._ensure_page)
        print(f"dtek-server: сторінку завантажено ({site.browser_name})", flush=True)
    except Exception as e:
        print(f"dtek-server: не вдалося завантажити сторінку заздалегідь: {e}", flush=True)
