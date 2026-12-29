"""Per-IP rate limits and the daily count of requests that bypass Caddy (port 8080 directly).

No API key any more: the key was baked into the APK, so it was never a secret. Instead every client IP gets
a budget; over it the server answers 429 {"error", "error_kind": "rate"} with Retry-After. IPs stay in memory
only and are never logged."""

import collections
import datetime
import hashlib
import math
import threading
import time

# bucket → (requests, seconds); "all" applies to every request, the per-route ones only to their route,
# "dtek" is one budget for the whole server: real requests to dtek-dnem.com.ua made for lookups, not answers from the
# cache (its anti-bot must not ban this VM because someone hammers /api/lookup from many IPs).
LIMITS = {"all": (60, 60), "apk": (10, 3600), "subscribe": (60, 3600), "lookup": (20, 60), "dtek": (40, 240)}
ROUTE_BUCKET = {"/api/apk": "apk", "/api/subscribe": "subscribe", "/api/lookup": "lookup"}
# sha256 of the API key baked into app versions before HTTPS: marks old apps in the 8080 statistics
OLD_KEY_SHA256 = "4b63c1c532f9af051c83eb5c381975fc9c16180db647e58fc36c8aeebb294213"
OUR_ROUTES = ("/api/health", "/api/version", "/api/apk", "/api/lookup", "/api/subscribe")
LOCAL = ("127.0.0.1", "::1")


def client_ip(peer, forwarded_for):
    """Caddy on this machine puts the real client into X-Forwarded-For; from anyone else that header is forged."""
    if peer in LOCAL and forwarded_for:
        return forwarded_for.split(",")[-1].strip()
    return peer


class RateLimiter:
    def __init__(self, limits=LIMITS, clock=time.monotonic):
        self.limits, self.clock = limits, clock
        self._hits = {}  # (bucket, ip) → deque of request times inside the window
        self._lock = threading.Lock()
        self._calls = 0

    def check(self, ip, path):
        """0 — allowed (and counted); otherwise whole seconds to wait. Refused requests are not counted."""
        return self._check([("all", ip)] + ([(ROUTE_BUCKET[path], ip)] if path in ROUTE_BUCKET else []))

    def check_server(self, bucket):
        """The same for a budget shared by the whole server (e.g. "dtek")."""
        return self._check([(bucket, "*")])

    def _check(self, keys):
        now = self.clock()
        with self._lock:
            self._calls += 1
            if self._calls % 1000 == 0:
                self._sweep(now)
            wait = 0.0
            for key in keys:
                count, window = self.limits[key[0]]
                q = self._hits.setdefault(key, collections.deque())
                while q and q[0] <= now - window:
                    q.popleft()
                if len(q) >= count:
                    wait = max(wait, q[0] + window - now)
            if wait:
                return max(1, math.ceil(wait))
            for key in keys:
                self._hits[key].append(now)
            return 0

    def _sweep(self, now):  # forget IPs that have been quiet for the longest window
        longest = max(window for _, window in self.limits.values())
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= now - longest]:
            del self._hits[key]


def _utc_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


class DirectStats:
    """How many requests still come to port 8080 directly (old app versions), one journal line per UTC day.
    The line for a day is printed by the first request of the next day."""

    def __init__(self, today=_utc_today, emit=print):
        self.today, self.emit = today, emit
        self._lock = threading.Lock()
        self._reset(today())

    def _reset(self, day):
        self.day, self.proxied, self.bot = day, 0, 0
        self.routes, self.versions = collections.Counter(), collections.Counter()

    def add(self, source, path, version):
        """source: "proxy" (via Caddy), "bot" (the Telegram bot on this machine) or "direct" (port 8080 from outside).
        version: X-App-Version, "стара" for old apps (they send the old key), "невідома" otherwise."""
        today = self.today()
        with self._lock:
            if today != self.day:
                self.emit(self.line())
                self._reset(today)
            if source == "proxy":
                self.proxied += 1
                return
            if source == "bot":
                self.bot += 1
                return
            route = path if path in OUR_ROUTES else "інше"
            self.routes[route] += 1
            if route != "інше":
                self.versions[version] += 1

    def line(self):
        direct = sum(self.routes.values())
        fmt = lambda c: ", ".join(f"{k} {v}" for k, v in c.most_common()) or "—"
        return (f"dtek-server: статистика {self.day}: напряму на 8080 — {direct} ({fmt(self.routes)}); "
                f"версії застосунку на 8080: {fmt(self.versions)}; через Caddy — {self.proxied}; бот Telegram — {self.bot}")


def app_version(headers):
    v = (headers.get("X-App-Version") or "").strip()
    if v.isdigit() and len(v) <= 6:
        return v
    key = headers.get("X-API-Key") or ""
    return "стара" if key and hashlib.sha256(key.encode()).hexdigest() == OLD_KEY_SHA256 else "невідома"
