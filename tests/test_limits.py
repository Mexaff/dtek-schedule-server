import datetime
import hashlib
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from dtek_server.app import make_handler
from dtek_server import limits
from dtek_server.limits import LIMITS, DirectStats, RateLimiter, app_version, client_ip
from tests.test_server import FakeSite


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class RateLimiterTest(unittest.TestCase):
    def test_windows(self):
        clock = Clock()
        rl = RateLimiter({**LIMITS, "all": (3, 60), "apk": (2, 3600)}, clock)
        self.assertEqual([rl.check("1.1.1.1", "/api/lookup") for _ in range(3)], [0, 0, 0])
        self.assertEqual(rl.check("1.1.1.1", "/api/lookup"), 60)  # 4th in the same minute
        self.assertEqual(rl.check("2.2.2.2", "/api/lookup"), 0)  # another IP has its own budget
        clock.t += 30
        self.assertEqual(rl.check("1.1.1.1", "/api/lookup"), 30)  # refused requests don't extend the wait
        clock.t += 31
        self.assertEqual(rl.check("1.1.1.1", "/api/apk"), 0)
        self.assertEqual(rl.check("1.1.1.1", "/api/apk"), 0)
        self.assertEqual(rl.check("1.1.1.1", "/api/apk"), 3600)  # the route limit, not the general one

    def test_lookup_and_server_budget(self):
        clock = Clock()
        rl = RateLimiter({**LIMITS, "dtek": (3, 60)}, clock)
        self.assertEqual([rl.check("1.1.1.1", "/api/lookup") for _ in range(21)][-2:], [0, 60])  # 20 a minute
        self.assertEqual([rl.check_server("dtek") for _ in range(4)], [0, 0, 0, 60])  # one budget for everyone

    def test_dtek_budget_spares_the_site(self):  # fourth review 22.12: 403 after about 40 requests in 4 minutes
        clock, waits = Clock(), []
        rl = RateLimiter(clock=clock)
        for _ in range(41):
            waits.append(rl.check_server("dtek"))
            clock.t += 3
        self.assertEqual(waits, [0] * 40 + [120])  # the first request leaves the 240 s window at 1240, now 1120
        clock.t = 1240.0
        self.assertEqual(rl.check_server("dtek"), 0)

    def test_client_ip(self):
        self.assertEqual(client_ip("127.0.0.1", "203.0.113.5"), "203.0.113.5")  # from Caddy
        self.assertEqual(client_ip("127.0.0.1", "10.0.0.1, 203.0.113.5"), "203.0.113.5")  # the hop Caddy added
        self.assertEqual(client_ip("198.51.100.7", "203.0.113.5"), "198.51.100.7")  # forged header from outside
        self.assertEqual(client_ip("127.0.0.1", None), "127.0.0.1")

    def test_app_version(self):
        self.assertEqual(app_version({"X-App-Version": "9"}), "9")
        old = "old-app-key"
        limits.OLD_KEY_SHA256, saved = hashlib.sha256(old.encode()).hexdigest(), limits.OLD_KEY_SHA256
        try:
            self.assertEqual(app_version({"X-API-Key": old}), "стара")
            self.assertEqual(app_version({"X-API-Key": "something-else"}), "невідома")  # not our old key
        finally:
            limits.OLD_KEY_SHA256 = saved
        self.assertEqual(app_version({"X-App-Version": "<script>"}), "невідома")


class DirectStatsTest(unittest.TestCase):
    def test_one_line_per_day(self):
        day, lines = [datetime.date(2026, 12, 14)], []
        st = DirectStats(today=lambda: day[0], emit=lines.append)
        st.add("direct", "/api/version", "стара")
        st.add("direct", "/api/version", "стара")
        st.add("direct", "/.env", "невідома")
        st.add("proxy", "/api/lookup", "9")
        st.add("bot", "/api/lookup", "невідома")  # the Telegram bot is not an old app on 8080
        self.assertEqual(lines, [])
        day[0] = datetime.date(2026, 12, 15)
        st.add("direct", "/api/apk", "стара")
        self.assertEqual(lines, ["dtek-server: статистика 2026-12-14: напряму на 8080 — 3 (/api/version 2, інше 1); "
                                 "версії застосунку на 8080: стара 2; через Caddy — 1; бот Telegram — 1"])


class Http429Test(unittest.TestCase):
    def setUp(self):
        limiter = RateLimiter({**LIMITS, "all": (2, 60), "dtek": (1, 60)})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite(), limiter=limiter,
                                                                        cek_lookup=lambda a: {"address": a}))
        self.httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, forwarded, path="/api/health"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}{path}",
                                     headers={"X-Forwarded-For": forwarded} if forwarded else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, e.headers, json.loads(e.read())

    def test_429_per_forwarded_ip(self):  # the test client connects from 127.0.0.1, like Caddy
        self.assertEqual([self.get("203.0.113.5")[0] for _ in range(2)], [200, 200])
        status, headers, body = self.get("203.0.113.5")
        self.assertEqual((status, body["error_kind"], headers["Retry-After"]), (429, "rate", "60"))
        self.assertIn("60 с", body["error"])
        self.assertEqual(self.get("203.0.113.6")[0], 200)  # another phone behind Caddy is not affected

    def test_server_wide_dtek_budget(self):  # "dtek": 1 a minute in setUp
        lookup = "/api/lookup?address=%D0%94%D0%BD%D1%96%D0%BF%D1%80%D0%BE%2C%20%D0%9A%D0%B0%D0%BB%D0%B8%D0%BD%D0%BE%D0%B2%D0%B0%2C%20116"
        self.assertEqual(self.get("203.0.113.7", lookup)[0], 200)
        status, headers, body = self.get("203.0.113.8", lookup)  # another IP, same server-wide budget
        self.assertEqual((status, body["error_kind"], headers["Retry-After"]), (429, "rate", "60"))
        self.assertEqual(self.get("203.0.113.8", lookup + "&provider=cek")[0], 200)  # ЦЕК is not DTEK

    def test_bot_direct_calls_are_not_limited(self):  # this machine without XFF = the bot; "all" is 2 here
        self.assertEqual([self.get(None)[0] for _ in range(5)], [200] * 5)
        lookup = "/api/lookup?address=%D0%94%D0%BD%D1%96%D0%BF%D1%80%D0%BE%2C%20%D0%9A%D0%B0%D0%BB%D0%B8%D0%BD%D0%BE%D0%B2%D0%B0%2C%20116"
        self.assertEqual([self.get(None, lookup)[0] for _ in range(2)], [200, 429])  # the DTEK budget still holds

    def test_health_has_no_subscription_count(self):
        self.assertNotIn("subscriptions", self.get("203.0.113.9")[2])


if __name__ == "__main__":
    unittest.main()
