import contextlib
import io
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from dtek_server.address import AddressError
from dtek_server.app import make_handler
from dtek_server.cek import CekError
from dtek_server.limits import LIMITS, RateLimiter
import queue
from unittest import mock

from dtek_server import site as site_module
from dtek_server.site import BudgetExceeded, Site, SiteDown, SiteError, build_result

SITE = {
    "factData": {"1795730400": {"GPV14.1": {str(k): ("no" if k <= 2 else "yes") for k in range(1, 25)}}},
    "factUpdate": "27.11.2026 11:18",
    "days": [{"ts": "1795730400", "date": "2026-11-27"}],
    "names": {"GPV14.1": "Черга 14.1"},
    "notice": "Оголошення",
}
HOUSE = {"sub_type": "", "start_date": "", "end_date": "", "type": "", "sub_type_reason": ["GPV14.1"]}
EMERGENCY = {"sub_type": "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)",
             "start_date": "13:02 27.11.2026", "end_date": "02:15 28.11.2026", "type": "2"}


class BuildResultTest(unittest.TestCase):
    def test_result(self):
        r = build_result(SITE, "2026-11-27", "м. Дніпро", "вул. Калинова", {"data": {"116": HOUSE}, "updateTimestamp": "20:20"},
                         {"data": {"-": EMERGENCY}}, "116")
        self.assertEqual(r["address"], "м. Дніпро, вул. Калинова, 116")
        self.assertEqual((r["group"], r["group_name"]), ("GPV14.1", "Черга 14.1"))
        self.assertFalse(r["current"]["outage"])
        self.assertTrue(r["emergency"])  # city-wide emergency counts even if the house itself is fine
        today = r["schedule"]["today"]["groups"]["GPV14.1"]
        self.assertEqual(today["off"], ["00:00-02:00"])
        self.assertIsNone(r["schedule"]["tomorrow"])  # 28.11 not published
        self.assertEqual(r["info_updated"], "20:20")

    def test_popup_decides_city_emergency(self):
        popup = "В м. Марганець діють екстрені відключення.\nДля решти області діють стабілізаційні відключення."
        stab = {"sub_type": "Стабілізаційне відключення (Згідно графіку погодинних відключень)",
                "start_date": "16:17 03.12.2026", "end_date": "22:30 03.12.2026", "type": "2"}

        def build(city, record, notice=popup):
            return build_result({**SITE, "notice": notice}, "2026-11-27", city, "вул. Калинова",
                                {"data": {"116": HOUSE}}, {"data": {"-": record}}, "116")

        r = build("м. Марганець", stab)  # popup: emergency here, though the record says «стабілізаційне»
        self.assertTrue(r["emergency"])
        self.assertEqual(r["city_notice"], {"reason": "В м. Марганець діють екстрені відключення",
                                            "start": None, "end": None, "emergency": True})
        r = build("м. Дніпро", stab)  # popup: not here → the record stays, not emergency
        self.assertEqual((r["emergency"], r["city_notice"]["reason"], r["city_notice"]["emergency"]),
                         (False, stab["sub_type"], False))
        r = build("м. Дніпро", EMERGENCY)  # popup overrules an «Екстренні» record for a town it does not name
        self.assertEqual((r["emergency"], r["city_notice"]["emergency"]), (False, False))
        r = build("м. Дніпро", EMERGENCY, notice="Оголошення")  # popup silent → the record decides, as before
        self.assertTrue(r["emergency"])

    def test_popup_accidents(self):  # аварійні: schedules hold → no emergency, but every client sees it in reason
        popup = ("За наказом НЕК Укренерго сьогодні діють стабілізаційні відключення електроенергії. "
                 "Частина м. Дніпро та Дніпровський район, м. Марганець - аварійні відключення.")
        sentence = "Частина м. Дніпро та Дніпровський район, м. Марганець - аварійні відключення"
        stab = {"sub_type": "Стабілізаційне відключення (Згідно графіку погодинних відключень)",
                "start_date": "16:17 03.12.2026", "end_date": "22:30 03.12.2026", "type": "2"}

        def build(city, record):
            return build_result({**SITE, "notice": popup}, "2026-11-27", city, "вул. Калинова",
                                {"data": {"116": HOUSE}}, {"data": {"-": record} if record else {}}, "116")

        r = build("м. Дніпро", stab)
        self.assertEqual((r["emergency"], r["city_notice"]["emergency"], r["city_notice"]["reason"]),
                         (False, False, f"{stab['sub_type']}. {sentence}"))
        self.assertEqual(r["city_notice"]["end"], stab["end_date"])
        r = build("м. Марганець", None)  # no city record → one made from the popup sentence
        self.assertEqual(r["city_notice"], {"reason": sentence, "start": None, "end": None, "emergency": False})
        self.assertTrue(r["schedule"]["today"]["groups"]["GPV14.1"]["available"])  # schedules still shown
        r = build("м. Павлоград", stab)
        self.assertEqual(r["city_notice"]["reason"], stab["sub_type"])
        self.assertIsNone(build("м. Павлоград", None)["city_notice"])

    def test_errors(self):
        with self.assertRaises(AddressError):
            build_result(SITE, "2026-11-27", "c", "s", {"data": {"116": HOUSE}}, {}, "999")
        with self.assertRaises(SiteError):
            build_result(SITE, "2026-11-27", "c", "s", {"result": False}, {}, "116")


class FakeSite:
    def lookup(self, address, budget=None):
        if budget and (wait := budget()):  # nothing is cached here: every lookup is a request to the site
            raise BudgetExceeded(wait)
        if "погана" in address:
            raise AddressError("Вулиця не знайдена")
        if "збій" in address:
            raise SiteError("антибот")
        return {"address": address}

    def status(self):
        return {"browser": "fake"}


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite(), cek_lookup=fake_cek))
        self.httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_codes(self):
        self.assertEqual(self.get("/api/lookup?address=" + quote("Дніпро, Калинова, 116")),
                         (200, {"address": "Дніпро, Калинова, 116", "provider": "dtek", "elapsed_s": 0.0}))
        self.assertEqual(self.get("/api/lookup?address=" + quote("погана"))[0], 400)
        status, body = self.get("/api/lookup?address=" + quote("збій"))
        self.assertEqual((status, body["error_kind"]), (503, "site"))
        self.assertEqual(self.get("/api/lookup")[0], 400)
        self.assertEqual(self.get("/api/lookup?address=" + "a" * 201)[0], 400)
        self.assertEqual(self.get("/api/health"), (200, {"ok": True, "browser": "fake"}))
        self.assertEqual(self.get("/nope")[0], 404)
        # no API key any more: old apps still send theirs, it is simply ignored
        self.assertEqual(self.get("/api/health", {"X-API-Key": "old-key"})[0], 200)

    def test_provider(self):
        status, body = self.get("/api/lookup?provider=cek&address=" + quote("Павлоград, Шинна, 3"))
        self.assertEqual((status, body["source"], body["provider"]), (200, "cek-fake", "cek"))
        status, body = self.get("/api/lookup?provider=cek&address=" + quote("дтек"))  # house on the DTEK schedule
        self.assertEqual((status, body["error_kind"]), (400, "address"))
        status, body = self.get("/api/lookup?provider=cek&address=" + quote("збій"))
        self.assertEqual((status, body["error_kind"]), (503, "site"))
        status, body = self.get("/api/lookup?provider=xyz&address=" + quote("Дніпро, Калинова, 116"))
        self.assertEqual((status, body["error_kind"]), (400, "request"))


class GarbledRequestTest(unittest.TestCase):
    def test_gets_400_not_a_crash(self):  # internet scanners send non-HTTP bytes; logging them used to raise
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite()))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with contextlib.redirect_stdout(io.StringIO()), socket.create_connection(("127.0.0.1", httpd.server_port)) as s:
                s.sendall(b"\x16\x03\x01\x02\x00garbage\r\n\r\n")
                self.assertTrue(s.recv(100).startswith(b"HTTP/1.0 400"))
        finally:
            httpd.shutdown()
            httpd.server_close()


class StuckBrowserTest(unittest.TestCase):  # review 22.12: a hung page must not stall the server forever
    def stub(self):
        s = Site.__new__(Site)  # no worker thread, no browser
        s._jobs, s._busy_since = queue.Queue(), None
        s._worker, s._launch_failures = threading.current_thread(), 0
        s._refusals, s._pause_until, s._gate = 0, 0.0, threading.Lock()
        s.proxy_file = s._proxy = None
        return s

    def test_job_nobody_waits_for_is_cancelled(self):
        s = self.stub()
        with self.assertRaises(TimeoutError):
            s.call(lambda: None, timeout=0.05)
        _, _, fut = s._jobs.get_nowait()
        self.assertFalse(fut.set_running_or_notify_cancel())  # the worker will skip it

    def test_watchdog_exits_on_a_stuck_job_only(self):
        s, exits = self.stub(), []

        def exit_(code):
            exits.append(code)
            raise SystemExit  # leave the watchdog loop

        with mock.patch.object(site_module, "STUCK_JOB_S", 0.05), contextlib.redirect_stdout(io.StringIO()) as log:
            s._busy_since = time.monotonic()  # a job that has just started
            t = threading.Thread(target=lambda: self.assertRaises(SystemExit, s._watchdog, 0.01, exit_), daemon=True)
            t.start()
            time.sleep(0.03)
            self.assertEqual(exits, [])
            t.join(2)
        self.assertEqual(exits, [1])
        self.assertIn("браузер завис", log.getvalue())

    def watchdog_exits(self, s):
        """Does the watchdog end the process within a few checks?"""
        checks = []

        def sleep(_):
            checks.append(1)
            if len(checks) > 3:
                raise StopIteration

        def exit_(code):
            raise SystemExit(code)
        with mock.patch.object(site_module.time, "sleep", sleep), contextlib.redirect_stdout(io.StringIO()):
            try:
                s._watchdog(0, exit_)
            except SystemExit:
                return True
            except StopIteration:
                return False

    def test_dead_browser_thread_ends_the_process(self):  # second review 22.12
        s = self.stub()
        self.assertFalse(self.watchdog_exits(s))
        s._worker = threading.Thread(target=lambda: None)
        s._worker.start()
        s._worker.join()
        self.assertTrue(self.watchdog_exits(s))

    def browser(self, launch):
        s = self.stub()
        s._browser = s._page = s._site = s.loaded_at = None
        s.url, s.browser_choice, s._answers, s.page_ttl, s.answer_ttl = "http://x", "chromium", {}, 300, 60
        s._pw = mock.Mock()
        s._pw.chromium.launch.side_effect = launch
        return s

    def test_browser_that_never_starts_ends_the_process(self):
        s = self.browser(RuntimeError("driver is gone"))
        for expected in (False, True):  # two launches per attempt, three in a row is enough
            with self.assertRaises(SiteDown):
                s._ensure_page()
            self.assertEqual(self.watchdog_exits(s), expected)

    def test_unreachable_site_does_not_end_the_process(self):
        browser = mock.Mock()
        browser.new_context.return_value.new_page.return_value.goto.side_effect = RuntimeError("net::ERR_TIMED_OUT")
        s = self.browser(lambda **_: browser)
        for _ in range(10):
            with self.assertRaises(SiteDown):
                s._ensure_page()
        self.assertFalse(self.watchdog_exits(s))


class DtekBudgetTest(unittest.TestCase):  # second review 22.12: cached answers used up the budget
    def setUp(self):
        s = self.site = Site.__new__(Site)
        s._site = {**SITE, "streets": {"м. Дніпро": ["вул. Калинова", "вул. Інша"]}}
        s.loaded_at, s.page_ttl, s.answer_ttl, s._answers = time.time(), 300, 60, {}
        s._refusals, s._pause_until = 0, 0.0
        s.call = lambda fn, *args, timeout=180: fn(*args)  # no worker thread
        s._reset = lambda: self.fail("the page must be kept")
        self.asked = []

        def evaluate(js, arg=None):
            if arg is None:
                return "2026-11-27"
            self.asked.append(arg["street"])
            return {"data": {"116": HOUSE} if arg["street"] else {"-": {}}}
        s._page = mock.Mock(evaluate=evaluate)
        limiter = RateLimiter({**LIMITS, "dtek": (3, 60)})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(s, limiter=limiter))
        self.httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, street):
        url = f"http://127.0.0.1:{self.httpd.server_port}/api/lookup?address=" + quote(f"Дніпро, {street}, 116")
        try:
            with urllib.request.urlopen(url) as r:
                return r.status
        except urllib.error.HTTPError as e:
            self.retry_after = int(e.headers["Retry-After"])
            return e.code

    def test_only_real_requests_count(self):
        self.assertEqual([self.get("Калинова") for _ in range(10)], [200] * 10)
        self.assertEqual(self.asked, ["вул. Калинова", ""])  # 2 of 3 spent
        self.assertEqual(self.get("Інша"), 200)  # the third; the city record is cached
        self.site._answers.clear()
        self.assertEqual(self.get("Калинова"), 429)
        self.assertTrue(1 <= self.retry_after <= 60)
        self.assertEqual(len(self.asked), 3)  # refused before going to the site
        self.assertEqual(self.site.lookup_exact("м. Дніпро", "вул. Калинова", "116")["house"], "116")  # the poll: no budget

    def test_page_load_counts(self):
        loads = []
        self.site._load = lambda: loads.append(1)
        self.site.loaded_at = 0  # the page is out of date on every request
        self.get("Калинова")
        self.assertEqual((len(loads), self.asked), (2, ["вул. Калинова"]))  # page, page, street = 3; the city is refused

    def test_block_is_told_from_one_bad_answer(self):
        self.site._reset = lambda: None
        for text, down in (("getHomeNum: HTTP 403", True), ("getHomeNum: timeout", True), ("getHomeNum: HTTP 500", False)):
            self.site._answers.clear()
            self.site._page = mock.Mock(evaluate=mock.Mock(side_effect=RuntimeError(text)))
            with self.assertRaises(SiteError) as e, contextlib.redirect_stdout(io.StringIO()):
                self.site.lookup_exact("м. Дніпро", "вул. Калинова", "116")
            self.assertEqual(isinstance(e.exception, SiteDown), down, text)


class RefusalPauseTest(unittest.TestCase):
    ADDRESS = "Дніпро, Калинова, 116"

    def setUp(self):
        self.now = 1000.0
        clock = mock.Mock(time=lambda: self.now, monotonic=lambda: self.now)
        playwright = mock.MagicMock()
        playwright.sync_playwright.return_value.__enter__.return_value.chromium.launch.side_effect = self.launch
        for patch in (mock.patch.object(site_module, "time", clock),
                      mock.patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright})):
            patch.start()
            self.addCleanup(patch.stop)
        log = contextlib.redirect_stdout(io.StringIO())
        self.log = log.__enter__()
        self.addCleanup(log.__exit__, None, None, None)

        self.stub, self.home_error, self.goto_errors, self.launch_error = False, None, [], None  # how the site behaves
        self.launches = self.loads = self.asked = self.spent = 0
        self.loading, self.go_on = threading.Event(), threading.Event()
        self.go_on.set()
        with mock.patch.object(site_module.threading, "Thread"):  # the watchdog would see the fake clock jump
            self.site = Site("http://x", "chromium")
        threading.Thread(target=self.site._run, daemon=True).start()

    def launch(self, **kw):
        self.launches += 1
        self.launch_kwargs = kw
        if self.launch_error:
            raise self.launch_error
        browser = mock.Mock()
        browser.new_context.return_value.new_page.return_value = mock.Mock(
            goto=self.goto, evaluate=self.evaluate, is_closed=lambda: False)
        return browser

    def goto(self, *_, **__):
        self.loads += 1
        self.loading.set()
        self.go_on.wait(5)
        if self.goto_errors:
            raise self.goto_errors.pop(0)

    def evaluate(self, js, arg=None):
        if js == site_module._READ_SITE_JS:
            return None if self.stub else {**SITE, "streets": {"м. Дніпро": ["вул. Калинова"]}}
        if arg is None:
            return "2026-11-27"
        self.asked += 1
        if self.home_error:
            raise RuntimeError(f"Page.evaluate: Error: {self.home_error}\n    at x")
        return {"data": {"116": HOUSE} if arg["street"] else {"-": {}}}

    def spend(self):
        self.spent += 1
        return 0

    def lookup(self):
        """None — answered; otherwise the error."""
        try:
            self.site.lookup(self.ADDRESS, self.spend)
        except Exception as e:
            return e

    def pauses(self):
        return [int(m) for m in re.findall(r"пауза (\d+) хв", self.log.getvalue())]

    def test_every_refusal_starts_a_pause(self):
        for stub, home_error in ((True, None), (False, "getHomeNum: HTTP 403"), (False, "getHomeNum: HTTP 429"),
                                 (False, "getHomeNum: HTTP 200")):  # 200: not JSON, an anti-bot page
            with self.subTest(home_error or "stub"):
                self.setUp()
                self.stub, self.home_error = stub, home_error
                errors = [self.lookup()]
                self.assertEqual(self.loads, 1)  # no retry with a new browser
                before = self.launches, self.loads, self.asked, self.spent
                self.now += 61
                errors.append(self.lookup())
                with self.assertRaises(SiteDown):  # the poll
                    self.site.lookup_exact("м. Дніпро", "вул. Калинова", "116")
                self.assertEqual((self.launches, self.loads, self.asked, self.spent), before)
                self.assertEqual([type(e) for e in errors], [SiteDown] * 2)
                self.assertEqual([str(e) for e in errors], [
                    f"Сайт ДТЕК тимчасово не відповідає нашому серверу. Спробуйте через {m} хв." for m in (5, 4)])
                lines = self.log.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn(home_error or "DisconSchedule", lines[0])
                self.assertNotIn("Калинова", lines[0])

    def test_queue_is_closed_at_once(self):
        self.stub = True
        self.go_on.clear()
        errors, ran = [], []
        threads = [threading.Thread(target=lambda: errors.append(self.lookup())) for _ in range(4)]
        for t in threads:
            t.start()
        self.assertTrue(self.loading.wait(5))
        with self.assertRaises(TimeoutError):
            self.site.call(lambda: ran.append(1), timeout=0.05)  # nobody waits for it any more
        while self.site._jobs.qsize() < 4:
            time.sleep(0.01)
        self.go_on.set()
        for t in threads:
            t.join(5)
        self.assertEqual([type(e) for e in errors], [SiteDown] * 4)
        self.assertEqual((self.loads, self.spent, self.pauses(), ran), (1, 1, [5], []))

    def test_pause_grows_and_ends_with_an_answer(self):
        self.stub = True
        for i, minutes in enumerate((5, 10, 20, 30, 30), 1):
            self.assertIsInstance(self.lookup(), SiteDown)
            self.assertEqual((self.loads, self.pauses()[-1]), (i, minutes))  # one load per probe
            self.now += minutes * 60 - 1
            self.assertIsInstance(self.lookup(), SiteDown)
            self.assertEqual(self.loads, i)
            self.now += 1
        self.stub, self.home_error = False, "getHomeNum: HTTP 403"  # the page opens, but the answers are refused
        self.lookup()
        self.assertEqual(self.pauses(), [5, 10, 20, 30, 30, 30])
        self.assertNotIn("знову відповідає", self.log.getvalue())
        self.now += 30 * 60
        self.home_error = None
        self.assertEqual([self.lookup(), self.lookup()], [None, None])
        self.assertEqual(self.log.getvalue().count("знову відповідає"), 1)
        self.now += 301
        self.stub = True
        self.lookup()
        self.assertEqual(self.pauses()[-1], 5)

    def test_nobody_waits_for_the_probe(self):
        self.stub = True
        self.lookup()
        self.now += 5 * 60
        self.stub = False
        self.loading.clear()
        self.go_on.clear()
        answers = []
        probe = threading.Thread(target=lambda: answers.append(self.lookup()))
        probe.start()
        self.assertTrue(self.loading.wait(5))
        self.assertEqual(str(self.lookup()),
                         "Сайт ДТЕК тимчасово не відповідає нашому серверу. Спробуйте через кілька хвилин.")
        self.assertEqual(answers, [])  # the probe is still going
        self.go_on.set()
        probe.join(5)
        self.assertEqual((answers, self.lookup(), self.loads), ([None], None, 2))

    def test_other_failures_do_not_start_a_pause(self):
        self.goto_errors = [RuntimeError("Target crashed")]
        self.assertIsNone(self.lookup())
        self.assertEqual((self.launches, self.loads), (2, 2))  # retried with a new browser
        self.site._answers.clear()
        self.home_error = "getHomeNum: timeout"
        self.assertIsInstance(self.lookup(), SiteDown)
        self.launch_error = RuntimeError("driver is gone")
        self.assertIsInstance(self.lookup(), SiteDown)
        self.assertEqual(self.site._launch_failures, 2)  # the watchdog still counts them
        self.goto_errors, self.launch_error = [RuntimeError("net::ERR_TIMED_OUT")] * 2, None
        self.assertIsInstance(self.lookup(), SiteDown)
        self.home_error = None
        self.assertIsNone(self.lookup())
        self.assertEqual(self.log.getvalue(), "")
        self.assertIsNone(self.launch_kwargs["proxy"])  # no DTEK_PROXY_FILE: direct, as before

    def proxy_file(self, text):
        path = Path(tempfile.mkdtemp()) / "proxy"
        path.write_text(text, encoding="utf-8")
        self.site.proxy_file = str(path)

    def test_proxy_from_file(self):
        self.proxy_file("\ufeffp.example:3128:someuser:secretpw\r\n")  # saved on Windows: BOM, CRLF
        self.assertIsNone(self.lookup())
        self.assertEqual(self.launch_kwargs["proxy"],
                         {"server": "http://p.example:3128", "username": "someuser", "password": "secretpw"})
        self.assertEqual(self.log.getvalue(), "dtek-server: браузер ДТЕК іде на сайт через проксі\n")
        for bad in ("p.example:3128:someuser", "p.example:port:someuser:secretpw", ""):
            with self.subTest(bad):
                self.proxy_file(bad)
                self.site._reset()  # the next request launches a new browser and re-reads the file
                self.assertIsNone(self.lookup())
                self.assertIsNone(self.launch_kwargs["proxy"])
        self.site.proxy_file += ".missing"
        self.site._reset()
        self.assertIsNone(self.lookup())
        self.assertIsNone(self.launch_kwargs["proxy"])
        log = self.log.getvalue()
        self.assertEqual(log.count("файл проксі не розібрано — браузер ДТЕК іде на сайт напряму"), 4)
        for secret in ("p.example", "3128", "someuser", "secretpw"):
            self.assertNotIn(secret, log)

    def test_dead_proxy_starts_a_pause(self):
        error = "Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at http://x"
        self.goto_errors = [RuntimeError(error)] * 2
        self.assertIsInstance(self.lookup(), SiteDown)  # no proxy: an ordinary failure, retried
        self.assertEqual((self.loads, self.pauses()), (2, []))
        self.proxy_file("p.example:3128:someuser:secretpw")
        for message in (error, "Page.goto: net::ERR_PROXY_CONNECTION_FAILED at http://x",
                        "Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at http://x"):  # 407: wrong password
            with self.subTest(message):
                loads = self.loads
                self.goto_errors = [RuntimeError(message)] * 2
                self.assertEqual(str(self.lookup()), "Сайт ДТЕК тимчасово не відповідає нашому серверу. "
                                 f"Спробуйте через {self.pauses()[-1] if self.pauses() else 5} хв.")
                self.assertEqual(self.loads, loads + 1)  # no retry: a new browser would use the same proxy
                self.now += self.pauses()[-1] * 60
        self.assertEqual(self.pauses(), [5, 10, 20])
        self.assertIn("проксі не відповідає або не пускає", self.log.getvalue())
        self.assertNotIn("secretpw", self.log.getvalue())


class IdleConnectionTest(unittest.TestCase):
    def test_silent_connection_is_closed_but_slow_lookup_is_not(self):  # review 22.12
        class SlowSite(FakeSite):
            def lookup(self, address, budget=None):
                time.sleep(1.0)  # the browser works longer than the socket timeout
                return {"address": address}
        handler = make_handler(SlowSite())
        handler.timeout, handler.log_message = 0.3, lambda *a: None
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with socket.create_connection(("127.0.0.1", httpd.server_port)) as s:
                s.settimeout(5)
                started = time.monotonic()
                self.assertEqual(s.recv(100), b"")  # sent nothing: the server hung up on its own
                self.assertLess(time.monotonic() - started, 3)
            url = f"http://127.0.0.1:{httpd.server_port}/api/lookup?address=" + quote("Дніпро, Калинова, 116")
            with urllib.request.urlopen(url) as r:
                self.assertEqual(r.status, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()


class ApkTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite(), apk_dir=self.dir))
        self.httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path):  # as a phone through Caddy: requests straight from this machine are the bot's, not limited
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}{path}",
                                     headers={"X-Forwarded-For": "203.0.113.5"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_no_release(self):
        for path in ("/api/version", "/api/apk"):
            status, _, body = self.get(path)
            self.assertEqual((status, json.loads(body)["error_kind"]), (404, "request"))
        (self.dir / "version.json").write_text('{"version_code": 3, "version_name": "1.2"}')
        self.assertEqual(self.get("/api/version")[0], 404)  # version.json without the APK is not a release

    def test_release(self):
        apk = bytes(range(256)) * 9000  # ~2.3 MB of binary data
        (self.dir / "DTEK.apk").write_bytes(apk)
        (self.dir / "version.json").write_text('﻿{"version_code": 3, "version_name": "1.2"}', encoding="utf-8")  # BOM from PowerShell
        status, _, body = self.get("/api/version")
        self.assertEqual((status, json.loads(body)), (200, {"version_code": 3, "version_name": "1.2"}))
        status, headers, body = self.get("/api/apk")
        self.assertEqual((status, headers["Content-Type"], int(headers["Content-Length"])),
                         (200, "application/vnd.android.package-archive", len(apk)))
        self.assertIn('filename="DTEK.apk"', headers["Content-Disposition"])
        self.assertEqual(body, apk)
        (self.dir / "version.json").write_text('{"version_code": 4, "version_name": "1.3"}')  # new release, no restart
        self.assertEqual(json.loads(self.get("/api/version")[2])["version_code"], 4)
        (self.dir / "version.json").write_text('{"version_code": "4"}')  # broken file
        self.assertEqual(self.get("/api/version")[0], 404)

    def test_apk_rate_limit(self):  # 10 downloads an hour per IP
        (self.dir / "DTEK.apk").write_bytes(b"apk")
        codes = [self.get("/api/apk")[0] for _ in range(11)]
        self.assertEqual(codes, [200] * 10 + [429])
        self.assertEqual(self.get("/api/version")[0], 404)  # other routes still work (no version.json here)


def fake_cek(address):
    if "дтек" in address:
        raise CekError("Цей будинок відключається за графіком ДТЕК", "address")
    if "збій" in address:
        raise CekError("Сайт ЦЕК недоступний")
    return {"address": address, "source": "cek-fake"}


if __name__ == "__main__":
    unittest.main()
