"""Push notifications: subscriptions (SQLite), change detection, Firebase Cloud Messaging.

A phone subscribes with its FCM token and an address. Every `interval` seconds the server re-runs the
lookup for each subscription (one getHomeNum per street thanks to Site's answer cache), compares it
with what the phone was last told and pushes only the differences: a new/changed schedule for the
address's черга, an outage at the house starting/changing/ending, a new city-wide notice."""

import datetime
import html
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import cek
from .address import AddressError
from .site import SiteDown, SiteError

PROVIDERS = {"dtek": "ДТЕК", "cek": "ЦЕК"}  # API name → site name in messages

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
NEWS_TTL = 6 * 3600  # an outage/city notice older than this is not worth showing to a phone that was offline
# shortcut: Kyiv as fixed UTC+2 (no tzdata on Windows), so in summer a schedule may live 1 h past midnight.
KYIV = datetime.timezone(datetime.timedelta(hours=2))


class Store:
    """token → (provider, city, street, house, last notified state, app version). One address per device."""

    def __init__(self, path):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._touched = set()  # tokens (un)subscribed since the last all(): the poll's copy of them is out of date
        with self._lock, self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS subs "
                             "(token TEXT PRIMARY KEY, city TEXT, street TEXT, house TEXT, state TEXT, "
                             "provider TEXT NOT NULL DEFAULT 'dtek')")
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(subs)")}
            if "provider" not in columns:  # db from before ЦЕК
                self._db.execute("ALTER TABLE subs ADD COLUMN provider TEXT NOT NULL DEFAULT 'dtek'")
            if "version" not in columns:  # db from before 1.8; old rows keep NULL = subscribed by an app before 1.8
                self._db.execute("ALTER TABLE subs ADD COLUMN version TEXT")
            if "sent" not in columns:  # Telegram only: {collapse_key: message_id} of the last message of each kind
                self._db.execute("ALTER TABLE subs ADD COLUMN sent TEXT")

    def add(self, token, result, provider="dtek", version=None):
        """version: limits.app_version() of the subscribing app ("9", "стара", "невідома")."""
        state = json.dumps(snapshot(result), ensure_ascii=False)  # phone already has this data: no push for it
        with self._lock, self._db:
            self._touched.add(token)
            self._db.execute("INSERT OR REPLACE INTO subs (token, city, street, house, state, provider, version) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (token, result["city"], result["street"], result["house"], state, provider, version))

    def sent(self, token):
        """{collapse_key: message_id}; re-subscribing (INSERT OR REPLACE in add) starts it afresh. The server only
        records them: they are for deleting a wrong mass push by hand, as the Bot API can't list a chat's history."""
        with self._lock:
            row = self._db.execute("SELECT sent FROM subs WHERE token = ?", (token,)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def save_sent(self, token, collapse_key, message_id):
        sent = self.sent(token)
        sent[collapse_key] = message_id
        with self._lock, self._db:
            self._db.execute("UPDATE subs SET sent = ? WHERE token = ?", (json.dumps(sent), token))

    def versions(self):
        """{version or None: number of subscriptions}."""
        with self._lock:
            return dict(self._db.execute("SELECT version, COUNT(*) FROM subs GROUP BY version").fetchall())

    def get(self, token):
        """(provider, address) of a subscription, address as lookup's result["address"]; None if not subscribed."""
        with self._lock:
            row = self._db.execute("SELECT provider, city, street, house FROM subs WHERE token = ?", (token,)).fetchone()
        return (row[0], f"{row[1]}, {row[2]}, {row[3]}") if row else None

    def has(self, token):
        with self._lock:
            return self._db.execute("SELECT 1 FROM subs WHERE token = ?", (token,)).fetchone() is not None

    def remove(self, token):
        with self._lock, self._db:
            self._touched.add(token)
            return self._db.execute("DELETE FROM subs WHERE token = ?", (token,)).rowcount > 0

    # The poll works on the copy all() gave it, for minutes; a subscription changed meanwhile (new address or
    # provider, unsubscribed, made anew) must not be overwritten or removed on the strength of that copy.
    def touched(self, token):
        with self._lock:
            return token in self._touched

    def remove_polled(self, token):
        with self._lock, self._db:
            return (token not in self._touched
                    and self._db.execute("DELETE FROM subs WHERE token = ?", (token,)).rowcount > 0)

    def save_state(self, token, state):
        with self._lock, self._db:
            if token in self._touched:
                return
            self._db.execute("UPDATE subs SET state = ? WHERE token = ?", (json.dumps(state, ensure_ascii=False), token))

    def all(self):
        """Every subscription, for one poll pass; touched() counts from here."""
        with self._lock:  # sorted by street so houses of one street hit Site's answer cache back to back
            rows = self._db.execute("SELECT token, provider, city, street, house, state FROM subs "
                                    "ORDER BY provider, city, street").fetchall()
            self._touched.clear()
        return [(t, p, c, s, h, json.loads(st)) for t, p, c, s, h, st in rows]

    def count(self):
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM subs").fetchone()[0]


def snapshot(result):
    """The parts of a lookup result that are worth a notification when they change."""
    days = {d["date"]: {g: {k: v for k, v in info.items() if k != "slots"} for g, info in d["groups"].items()}
            for d in result["schedule"].values() if d}
    return {"days": days, "current": result["current"], "city": result["city_notice"],
            "notice": result.get("address_notice")}  # ЦЕК only: «адреса в окремому графіку» etc.


def _date(iso):
    return f"{iso[8:10]}.{iso[5:7]}"


def _day_text(groups):
    parts = []
    for info in groups.values():
        if not info.get("available"):
            parts.append("Графік для вашої черги ще не опубліковано")
            continue
        text = ("Без світла: " + ", ".join(info["off"])) if info["off"] else "Відключень не заплановано"
        if info["maybe"]:
            text += "; можливо: " + ", ".join(info["maybe"])
        parts.append(text)
    return "\n".join(parts)


def _until_end_of(iso, now):
    """Seconds until midnight after that Kyiv day (at least a minute): a schedule is useless afterwards."""
    end = datetime.datetime.fromisoformat(iso).replace(tzinfo=KYIV) + datetime.timedelta(days=1)
    return max(60, int(end.timestamp() - now))


def changes(old, result, now=None):
    """Previous snapshot + fresh lookup → (list of (kind, collapse_key, ttl_s, title, body), new snapshot).

    collapse_key: a phone that is offline gets only the latest message per key (FCM keeps up to 4 keys),
    so a newer outage status replaces an older one, but a schedule never pushes out an outage."""
    now = time.time() if now is None else now
    new = snapshot(result)
    msgs = []
    for date, groups in new["days"].items():
        before = old["days"].get(date)
        if groups != before:
            title = f"{'Графік змінено' if before else 'Графік'} на {_date(date)}"
            msgs.append(("schedule", f"schedule-{date}", _until_end_of(date, now), title, _day_text(groups)))
    city, city_before = new["city"], old["city"]
    city_text = (f"{city['reason'] or ''}{', до ' + city['end'] if city['end'] else ''}" if city else "")
    emergency_before, emergency_now = bool(city_before and city_before["emergency"]), bool(city and city["emergency"])
    cancelled = emergency_before and not emergency_now  # notice gone or no longer emergency
    cur, before = new["current"], old["current"]
    if cur != before:
        if cur["outage"]:
            until = f", орієнтовно до {cur['estimated_end']}" if cur["estimated_end"] else ""
            msgs.append(("current", "current", NEWS_TTL, "Відключення за вашою адресою",
                         f"{cur['reason'] or 'Відключення'}{until}"))
        elif before and before["outage"] and not (cancelled and before["emergency"]):  # else: said by the cancel below
            reason = before["reason"] or "відключення"  # «Планові ремонтні роботи завершено»
            msgs.append(("current", "current", NEWS_TTL, f"{reason[:1].upper()}{reason[1:]} завершено", result["address"]))
    # City: only the start and the end of an emergency. Time/text updates and ordinary notices are not pushed
    # (the app still shows them from /api/lookup).
    if cancelled:
        msgs.append(("city", "city", NEWS_TTL, "По місту: Екстренні відключення скасовано",
                     city_text or "Знову діє графік відключень."))
    elif emergency_now and not emergency_before:
        msgs.append(("city", "city", NEWS_TTL, "По місту: Екстренні відключення", city_text))
    notice = new["notice"]
    if notice and notice != old.get("notice"):  # snapshots from before ЦЕК have no "notice"
        msgs.append(("notice", "notice", NEWS_TTL, "Повідомлення за вашою адресою", notice))
    return msgs, new


class Fcm:
    """FCM HTTP v1 sender authorized with a Firebase service-account JSON."""

    def __init__(self, credentials_file):
        from google.auth.transport.requests import AuthorizedSession  # pip install google-auth requests
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(credentials_file, scopes=[FCM_SCOPE])
        self._session = AuthorizedSession(creds)
        self._url = f"https://fcm.googleapis.com/v1/projects/{creds.project_id}/messages:send"
        self._lock = threading.Lock()  # requests.Session is not guaranteed thread-safe

    def valid(self, token):
        """FCM checks the token without delivering anything (validate_only). False — FCM rejects it;
        None — FCM could not be asked (then the subscription is accepted: FCM trouble must not block users)."""
        message = {"token": token, "notification": {"title": "check", "body": "check"}}
        try:
            with self._lock:
                r = self._session.post(self._url, json={"validate_only": True, "message": message}, timeout=10)
        except Exception as e:
            print(f"dtek-server: не вдалося перевірити токен FCM: {type(e).__name__}", flush=True)
            return None
        if r.status_code == 404 or (r.status_code == 400 and "registration token" in r.text):
            return False
        return True if r.status_code < 400 else None

    def send(self, token, title, body, data, collapse_key, ttl):
        """False if the token is dead (app uninstalled); raises on other errors."""
        message = {"token": token, "notification": {"title": title, "body": body}, "data": data,
                   "android": {"priority": "high", "collapse_key": collapse_key, "ttl": f"{ttl}s"}}
        with self._lock:
            r = self._session.post(self._url, json={"message": message}, timeout=30)
        if r.status_code == 404 or (r.status_code == 400 and "registration token" in r.text):  # unregistered / garbage
            self.last_gone = f"FCM HTTP {r.status_code}: {r.text[:100]}"
            return False
        if r.status_code >= 400:
            raise RuntimeError(f"FCM HTTP {r.status_code}: {r.text[:300]}")
        return True


class LogSender:
    """Used when no Firebase credentials / Telegram bot token are configured: prints instead of sending."""

    def send(self, token, title, body, data, collapse_key, ttl):
        print(f"push (не надіслано) {token[:8]}…: {title} [{collapse_key}, {ttl} с]", flush=True)  # no body: it may contain the address
        return True


TG_PREFIX = "tg:"  # "tg:<chat_id>": a subscription made by the Telegram bot (its own service on this machine)
TELEGRAM_VERSION = "telegram"  # the "version" stored for bot subscriptions (--stats counts them apart)


_TG_GONE = re.compile(r"bot was blocked|user is deactivated|bot was kicked|chat not found", re.I)


class TelegramSender:
    """Bot API sendMessage. The bot token is read from a file (the same one the bot uses)."""

    def __init__(self, token_file, store, bot_hook=None):
        """bot_hook: "host:port" of the bot (DTEK_BOT_HOOK); after each sent message it gets POST /api/changed
        {"chat_id", "message_id"} to refresh the pinned status in that chat at once (and to clean the message up
        later: the Bot API can't list a chat's history)."""
        self._url = f"https://api.telegram.org/bot{Path(token_file).read_text(encoding='utf-8').strip()}/"
        self.store = store
        self._hook = f"http://{bot_hook}/api/changed" if bot_hook else None
        self._hook_logged = -3600.0  # time.monotonic() of the last "bot did not answer" line

    def _call(self, method, payload):
        req = urllib.request.Request(self._url + method, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    def send(self, token, title, body, data, collapse_key, ttl):
        """False if the chat is gone (bot blocked / chat not found) → the subscription is removed; raises on other
        errors (network, 429) → state not saved, the message is tried again on the next poll. ttl: n/a."""
        chat = token[len(TG_PREFIX):]
        payload = {"chat_id": chat, "parse_mode": "HTML", "text": f"<b>{html.escape(title)}</b>\n{html.escape(body)}"}
        try:
            message_id = self._call("sendMessage", payload)["result"]["message_id"]
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:300]
            # only a chat that is really gone; other 403/400 (rights, "can't initiate conversation", …) are kept
            if e.code in (400, 403) and _TG_GONE.search(text):
                self.last_gone = f"Telegram HTTP {e.code}: {text[:100]}"
                return False
            raise RuntimeError(f"Telegram HTTP {e.code}: {text}") from None  # no URL: it contains the bot token
        except urllib.error.URLError as e:
            raise RuntimeError(f"Telegram: {e.reason}") from None
        self.store.save_sent(token, collapse_key, message_id)
        self._tell_bot(int(chat), message_id)
        return True

    def _tell_bot(self, chat_id, message_id):
        """Best effort, 2 s at most: a bot that is down must not hold up or break the push round."""
        if not self._hook:
            return
        req = urllib.request.Request(self._hook, data=json.dumps({"chat_id": chat_id, "message_id": message_id}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                if r.status == 200:
                    return
                error = f"HTTP {r.status}"
        except Exception as e:
            error = type(e).__name__
        if time.monotonic() - self._hook_logged > 3600:  # one line an hour; no chat id
            self._hook_logged = time.monotonic()
            print(f"dtek-server: бот не прийняв /api/changed ({error})", flush=True)


def token_kind(token):
    return "tg" if token.startswith(TG_PREFIX) else "fcm"


class Router:
    """"tg:…" tokens → Telegram, everything else → FCM."""

    def __init__(self, fcm, telegram):
        self.fcm, self.telegram = fcm, telegram

    def send(self, token, *args):
        target = self.telegram if token.startswith(TG_PREFIX) else self.fcm
        ok = target.send(token, *args)
        self.last_gone = getattr(target, "last_gone", "")
        return ok

    def valid(self, token):
        if token.startswith(TG_PREFIX):
            return True  # the bot made it; FCM has nothing to say about chat ids
        check = getattr(self.fcm, "valid", None)
        return check(token) if check else None


STREET_PAUSE_S = 5  # between different DTEK streets of one pass: no burst of requests for the site's anti-bot


class SentLog:
    """Journal lines about sent notifications: equal ones are counted together until flush().
    No address, token or message text. Never raises: the journal must not affect the sending."""

    def __init__(self):
        self._counts = {}  # "графік 22.12, ДТЕК, черга 14.1" → [Telegram, Android, failed]

    def add(self, kind, collapse_key, provider, groups, token, ok):
        try:
            what = {"schedule": f"графік {_date(collapse_key.removeprefix('schedule-'))}", "current": "статус за адресою",
                    "city": "по місту", "notice": "оголошення"}[kind]
            queues = ", ".join(g.removeprefix("GPV") for g in groups) or "—"
            counts = self._counts.setdefault(f"{what}, {PROVIDERS[provider]}, черга {queues}", [0, 0, 0])
            counts[2 if not ok else 0 if token_kind(token) == "tg" else 1] += 1
        except Exception:
            pass

    def flush(self):
        counts, self._counts = self._counts, {}
        try:
            for what, (telegram, android, bad) in counts.items():
                print(f"dtek-server: розсилка: {what}: Telegram {telegram}, Android {android}, помилок {bad}", flush=True)
        except Exception:
            pass


def poll_once(site, store, sender, cek_exact=cek.lookup_exact):
    log = SentLog()
    try:
        _poll(site, store, sender, cek_exact, log)
    finally:
        log.flush()


def _poll(site, store, sender, cek_exact, log):
    exact = {"dtek": site.lookup_exact, "cek": cek_exact}
    down = set()  # providers whose site failed in this pass: skip the rest of their subscriptions
    streak = {}  # provider → different streets that failed in a row (neighbours share one bad answer)
    bad = set()  # (provider, city, street) whose answer is bad for every house: don't ask again in this pass
    logged = set()  # providers whose first failure of the pass is in the journal
    asked = None  # the last DTEK street asked in this pass
    last = None  # the previous subscription's (provider, city, street)

    def failed(provider, where, error, at_once=False):
        """Two different streets in a row, or a sure sign of a block = the site is down: stop asking it."""
        streak.setdefault(provider, set()).add(where)
        if at_once or len(streak[provider]) >= 2:
            down.add(provider)
            print(f"dtek-server: опитування підписок {PROVIDERS[provider]} перервано: {_reason(error, where)}", flush=True)
        elif provider not in logged:
            print(f"dtek-server: помилка опитування однієї вулиці {PROVIDERS[provider]}: {_reason(error, where)}", flush=True)
        logged.add(provider)

    for token, provider, city, street, house, state in store.all():
        where = (city, street)
        if (provider, where) != last:
            log.flush()  # before the pause and the next request: the process may be killed there, without finally
            last = (provider, where)
        if provider in down or provider not in exact or (provider, *where) in bad:
            continue
        if provider == "dtek":
            if asked not in (None, where):
                time.sleep(STREET_PAUSE_S)  # here, not in the browser thread: users' lookups go on meanwhile
            asked = where
        try:
            result = exact[provider](city, street, house)
        except AddressError:
            streak.pop(provider, None)  # the site did answer
            continue  # the house vanished from the site's list; keep the subscription, try next time
        except cek.CekError as e:
            if e.kind != "address":
                bad.add((provider, *where))
                failed(provider, where, e)
            continue
        except (SiteDown, TimeoutError) as e:  # anti-bot, no page, stuck browser: every further request makes it worse
            failed(provider, where, e, at_once=True)
            continue
        except SiteError as e:
            bad.add((provider, *where))
            failed(provider, where, e)
            continue
        except Exception as e:  # maybe only this house's data: its neighbours are still asked
            failed(provider, where, e)
            continue
        streak.pop(provider, None)
        msgs, new = changes(state, result)
        try:
            for kind, key, ttl, title, body in msgs:
                if store.touched(token):
                    break  # unsubscribed or moved to another address while we were asking: this news is not for it
                ok = False
                try:
                    ok = sender.send(token, title, body, {"kind": kind, "address": result["address"]}, key, ttl)
                finally:
                    log.add(kind, key, provider, result.get("groups") or [], token, ok)
                if not ok:
                    if store.remove_polled(token):  # no token, chat id or address in the log
                        print(f"dtek-server: підписку видалено ({PROVIDERS[provider]}, {token_kind(token)}): "
                              f"{getattr(sender, 'last_gone', '') or 'одержувач недоступний'}", flush=True)
                    break
            else:
                store.save_state(token, new)
        except Exception as e:  # state not saved → the same notification is retried next pass
            print(f"dtek-server: не вдалося надіслати push: {e}", flush=True)


def _reason(error, where):
    """Error text for the journal, without the address; an unexpected exception — only its type."""
    text = str(error) if isinstance(error, (SiteError, cek.CekError)) else ""
    for name in where:
        text = text.replace(name, "…") if name else text
    return f"{type(error).__name__}: {text[:200]}"


def poll_forever(site, store, sender, interval):
    while True:
        time.sleep(interval)
        try:
            poll_once(site, store, sender)
        except Exception as e:
            print(f"dtek-server: помилка опитування підписок: {type(e).__name__}: {e}", flush=True)
