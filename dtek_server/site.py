"""Long-lived browser session on a DTEK shutdowns page.

The site is behind Incapsula, which rejects plain HTTP clients, so the page is opened in a real
headless browser (Edge on Windows if present, otherwise Playwright's Chromium) and kept open:
the schedule embedded in the page is re-read every `page_ttl` seconds, and per-address status is
fetched with the same getHomeNum request the site's own search form sends.

Playwright's sync API is bound to the thread that started it, so every browser call runs on one
worker thread; HTTP handler threads hand it jobs through a queue and wait on a Future."""

import datetime
import math
import os
import queue
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from .address import city_notice, current_status, parse_address, pick_house, pick_one, popup_accidents, popup_emergency, summarize_day

DEFAULT_URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"
# A browser job longer than this is stuck (a frozen page, a call with no timeout): the process exits and systemd
# (Restart=always) starts it again. The longest normal job is two page loads of 120 + 60 s plus getHomeNum calls
# of 30 s each, ≈ 7 min, so an unreachable site never trips it.
STUCK_JOB_S = 600
# The browser fails to start this many times in a row (e.g. Playwright's driver died) → the same way out. Launching
# does not touch the network, so an unreachable site never counts.
MAX_LAUNCH_FAILURES = 3
# The site refused us (an anti-bot page, HTTP 403 or 429) → don't touch it for this many minutes; each refusal in a row
# takes the next value, the last one repeats.
PAUSES_MIN = (5, 10, 20, 30)
BUNDLED_BROWSERS = Path(__file__).resolve().parent.parent / "browser"  # optional local Chromium
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
# Not needed for the data; skipping them makes page loads faster.
BLOCKED_TYPES = {"image", "font", "media"}
BLOCKED_HOSTS = ("hotjar.com", "google-analytics.com", "googletagmanager.com", "facebook.net",
                 "facebook.com", "doubleclick.net")

_READY_JS = "() => window.$ && typeof DisconSchedule !== 'undefined' && DisconSchedule.ajax && DisconSchedule.ajax.url"

_READ_SITE_JS = """() => {
  if (typeof DisconSchedule === 'undefined') return null;
  const kyivDate = d => d.toLocaleDateString('sv-SE', { timeZone: 'Europe/Kyiv' });  // YYYY-MM-DD
  const fact = DisconSchedule.fact || {};
  return {
    streets: DisconSchedule.streets || {},
    factData: fact.data || {},
    factUpdate: fact.update || null,
    days: Object.keys(fact.data || {}).map(ts => ({ ts, date: kyivDate(new Date(Number(ts) * 1000)) })),
    names: (DisconSchedule.preset && DisconSchedule.preset.sch_names) || {},
    notice: (document.querySelector('.m-attention__text')?.innerText || '').replace(/\\n{2,}/g, '\\n').trim() || null,
  };
}"""

_KYIV_TODAY_JS = "() => new Date().toLocaleDateString('sv-SE', { timeZone: 'Europe/Kyiv' })"

# street == '' asks for the city-wide record (answer.data["-"]).
_GET_HOME_NUM_JS = """({ city, street }) => new Promise((resolve, reject) => {
  // The site keeps street/house disabled until a city is picked; disabled fields are not serialized.
  $('#discon_form #street, #discon_form #house_num').prop('disabled', !street);
  $('#discon_form #city').val(city);
  $('#discon_form #street').val(street);
  $('#discon_form #house_num').val('');
  // timeout: $.post would wait forever on a connection the site never answers, and so would page.evaluate
  $.ajax({ url: DisconSchedule.ajax.url, type: 'POST', dataType: 'json', timeout: 30000,
           data: { method: 'getHomeNum', data: DisconSchedule.form.serializeArray() } })
    .done(resolve)
    .fail((x, status) => reject(new Error('getHomeNum: ' + (status === 'timeout' ? 'timeout' : 'HTTP ' + x.status))));
})"""


class SiteError(RuntimeError):
    """The site or the browser failed; retrying later may help."""


class SiteDown(SiteError):
    """Not one bad answer but the whole site: blocked, an anti-bot page, unreachable, or no browser to open it."""


class BudgetExceeded(Exception):
    """The server-wide budget of requests to the site is spent; .wait — seconds until the next one is allowed."""

    def __init__(self, wait):
        super().__init__(wait)
        self.wait = wait


def _block_extras(route):
    req = route.request
    if req.resource_type in BLOCKED_TYPES or any(h in req.url for h in BLOCKED_HOSTS):
        return route.abort()
    return route.continue_()


def build_result(site, today, city, street, answer, city_answer, house_query):
    """Site data + getHomeNum answers → the API response for one address (pure, no browser)."""
    data = (answer or {}).get("data")
    if not isinstance(data, dict):
        raise SiteError(f"Неочікувана відповідь getHomeNum: {str(answer)[:300]}")
    house_key = pick_house(house_query, data.keys())
    house = data[house_key]
    groups = house.get("sub_type_reason") or []
    if isinstance(groups, str):
        groups = [groups]

    def day(date):
        ts = next((d["ts"] for d in site["days"] if d["date"] == date), None)
        if ts is None:
            return None  # the site has not published this day
        out = {"date": date, "groups": {}}
        for g in groups:
            slots = site["factData"].get(ts, {}).get(g)
            # slots: the site's raw hour values ("1".."24" → yes/no/first/second/maybe/...) for clients drawing a chart
            out["groups"][g] = {"available": False} if not slots else {"available": True, **summarize_day(slots), "slots": slots}
        return out

    current = current_status(house)
    notice_city = city_notice(((city_answer or {}).get("data") or {}).get("-"))
    # The popup «Шановні клієнти!» is the authority on city-wide emergency outages: the per-address record ("-")
    # may say «Стабілізаційне відключення» while the popup already announces emergencies (and vice versa).
    city_emergency, sentence = popup_emergency(site["notice"], city, site.get("streets", {}).keys(),
                                               datetime.date.fromisoformat(today))
    if city_emergency is None:  # the popup is silent about the regime → trust the record
        city_emergency = bool(notice_city and notice_city["emergency"])
    elif city_emergency and not (notice_city and notice_city["emergency"]):
        notice_city = {"reason": sentence, "start": None, "end": None, "emergency": True}
    elif notice_city:
        notice_city["emergency"] = city_emergency
    # «аварійні відключення» in the popup: schedules still hold, so no emergency flag. Added to reason (no new field:
    # every client — bot, all app versions, desktop — already shows reason, and old apps may reject unknown keys)
    accidents = popup_accidents(site["notice"], city, site.get("streets", {}).keys(), datetime.date.fromisoformat(today))
    if accidents:
        notice_city = notice_city or {"reason": None, "start": None, "end": None, "emergency": False}
        reason = (notice_city["reason"] or "").rstrip(". ")
        notice_city["reason"] = f"{reason}. {accidents}" if reason else accidents
    tomorrow = (datetime.date.fromisoformat(today) + datetime.timedelta(days=1)).isoformat()
    return {
        "address": f"{city}, {street}, {house_key}",
        "city": city, "street": street, "house": house_key,  # site's exact names; subscriptions keep these
        "group": groups[0] if groups else None,
        "group_name": site["names"].get(groups[0], groups[0]) if groups else None,
        "groups": groups,
        "current": current,
        "emergency": current["emergency"] or city_emergency,
        "schedule": {"today": day(today), "tomorrow": day(tomorrow)},
        "notice": site["notice"],
        "city_notice": notice_city,
        "info_updated": (answer or {}).get("updateTimestamp"),
        "schedule_updated": site["factUpdate"],
    }


class Site:
    """One browser + one open page, driven from a single worker thread."""

    def __init__(self, url=DEFAULT_URL, browser="auto", page_ttl=300, answer_ttl=60, proxy_file=None):
        self.url, self.browser_choice = url, browser
        self.proxy_file = proxy_file  # host:port:user:pass for the DTEK browser only; re-read at every launch
        self._proxy = None  # what the current browser was launched with
        self.page_ttl = page_ttl  # how often the page (and its embedded schedule) is reloaded
        self.answer_ttl = answer_ttl  # getHomeNum answers are shared by everyone asking about the same street
        self.browser_name = None
        self.loaded_at = None  # time.time() of the last successful page load
        self._jobs = queue.Queue()
        self._answers = {}  # (city, street) → (time, answer)
        self._busy_since = None  # time.monotonic() when the current job started
        self._launch_failures = 0  # in a row
        self._refusals = 0  # in a row, until the site answers a getHomeNum again
        self._pause_until = 0.0  # time.monotonic()
        self._probe = None  # Future of the job let through after a pause
        self._gate = threading.Lock()
        self._worker = threading.Thread(target=self._run, name="dtek-browser", daemon=True)
        self._worker.start()
        threading.Thread(target=self._watchdog, name="dtek-watchdog", daemon=True).start()

    # --- called from any thread ---
    def call(self, fn, *args, timeout=180):
        fut = Future()
        with self._gate:
            if self._refusals:  # one job at a time tries the site after a pause; the others don't wait for it
                if self._paused() or (self._probe and not self._probe.done()):
                    raise self._pause_error()
                self._probe = fut
            self._jobs.put((fn, args, fut))
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            fut.cancel()  # still queued → the worker skips it: nobody is waiting for the answer any more
            raise

    def lookup(self, address_text, budget=None):
        """budget() is called before every real request to the site (not for cached answers): 0 — go ahead, otherwise
        seconds to wait → BudgetExceeded. None — no budget."""
        parse_address(address_text)  # fail fast on a malformed address without queueing behind browser work
        return self.call(self._lookup, address_text, budget)

    def lookup_exact(self, city, street, house):
        """Same as lookup, for names already matched against the site (stored subscriptions)."""
        return self.call(self._lookup_exact, city, street, house)

    def _paused(self):
        return time.monotonic() < self._pause_until

    def _pause_error(self):
        minutes = math.ceil((self._pause_until - time.monotonic()) / 60)
        return SiteDown("Сайт ДТЕК тимчасово не відповідає нашому серверу. Спробуйте через "
                        + (f"{minutes} хв." if minutes > 0 else "кілька хвилин."))

    def status(self):
        return {"browser": self.browser_name, "page_loaded_at": self.loaded_at, "url": self.url}

    # --- worker thread only ---
    def _run(self):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BUNDLED_BROWSERS))  # must precede driver start
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            self._pw, self._browser, self._page, self._site = pw, None, None, None
            while True:
                fn, args, fut = self._jobs.get()
                if not fut.set_running_or_notify_cancel():
                    continue
                self._busy_since = time.monotonic()
                try:
                    fut.set_result(fn(*args))
                except BaseException as e:
                    fut.set_exception(e)
                finally:
                    self._busy_since = None

    def _broken(self):
        """Why the browser can't recover without a restart of the process, or None."""
        since = self._busy_since
        if since is not None and time.monotonic() - since > STUCK_JOB_S:
            return f"браузер завис (завдання довше {STUCK_JOB_S} с)"
        if not self._worker.is_alive():
            return "потік браузера завершився"
        if self._launch_failures >= MAX_LAUNCH_FAILURES:
            return f"браузер не запускається ({self._launch_failures} рази поспіль)"
        return None

    def _watchdog(self, check_every=15, exit=os._exit):
        while True:
            time.sleep(check_every)
            if reason := self._broken():
                print(f"dtek-server: {reason} — процес завершується, systemd перезапустить службу", flush=True)
                exit(1)

    def _read_proxy(self):
        """The proxy for Playwright, or None (direct). Logs which one, never the proxy itself."""
        self._proxy = None
        if not self.proxy_file:
            return None
        try:
            host, port, user, password = Path(self.proxy_file).read_text(encoding="utf-8-sig").strip().split(":", 3)
            if not (host and port.isdigit() and user and password):
                raise ValueError
        except (OSError, ValueError):
            print("dtek-server: файл проксі не розібрано — браузер ДТЕК іде на сайт напряму", flush=True)
            return None
        print("dtek-server: браузер ДТЕК іде на сайт через проксі", flush=True)
        self._proxy = {"server": f"http://{host}:{port}", "username": user, "password": password}  # Chromium: no SOCKS auth
        return self._proxy

    def _launch(self):
        errors = []
        proxy = self._read_proxy()
        if self.browser_choice in ("auto", "edge"):
            try:
                return self._pw.chromium.launch(channel="msedge", headless=True, proxy=proxy), "edge"
            except Exception as e:  # Edge missing (e.g. on Linux) or broken
                errors.append(f"edge: {e}")
        if self.browser_choice in ("auto", "chromium"):
            try:
                return self._pw.chromium.launch(headless=True, proxy=proxy), "chromium"
            except Exception as e:
                errors.append(f"chromium: {e}")
        raise SiteDown("Не вдалося запустити браузер. " + " | ".join(e.splitlines()[0] for e in errors))

    def _reset(self):
        """Drop the browser so the next request starts clean (after crashes or anti-bot pages)."""
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        self._browser = self._page = self._site = self.loaded_at = None
        self._answers.clear()

    def _refused(self, reason):
        """Start the next pause; returns the error to raise."""
        minutes = PAUSES_MIN[min(self._refusals, len(PAUSES_MIN) - 1)]
        self._pause_until = time.monotonic() + minutes * 60
        self._refusals += 1
        print(f"dtek-server: сайт ДТЕК відмовив ({reason}) — пауза {minutes} хв", flush=True)
        return self._pause_error()

    def _load(self):
        if not self._browser or not self._browser.is_connected():
            self._reset()
            try:
                self._browser, self.browser_name = self._launch()
            except SiteDown:
                self._launch_failures += 1
                raise
            self._launch_failures = 0
        if not self._page or self._page.is_closed():
            ctx = self._browser.new_context(user_agent=USER_AGENT, locale="uk-UA", timezone_id="Europe/Kyiv")
            self._page = ctx.new_page()
            self._page.route("**/*", _block_extras)
        try:
            self._page.goto(self.url, wait_until="load", timeout=120_000)
        except Exception as e:  # a dead proxy or one that refuses us (407: wrong or expired password): a refusal
            if self._proxy and re.search(r"net::ERR_(?:PROXY_\w+|TUNNEL_CONNECTION_FAILED|NO_SUPPORTED_PROXIES|HTTP_RESPONSE_CODE_FAILURE)", str(e)):
                raise self._refused("проксі не відповідає або не пускає") from None
            raise
        try:
            self._page.wait_for_function(_READY_JS, timeout=60_000)
        except Exception:
            pass
        site = self._page.evaluate(_READ_SITE_JS)
        if not site:
            raise self._refused("на сторінці немає DisconSchedule: ймовірно, заглушка антибота")
        self._site, self.loaded_at = site, time.time()
        self._answers.clear()  # the page's updateFact changed — old answers may be stale

    @staticmethod
    def _spend(budget):
        if budget and (wait := budget()):
            raise BudgetExceeded(wait)

    def _ensure_page(self, budget=None):
        if self._site and time.time() - self.loaded_at < self.page_ttl:
            return
        if self._paused():  # queued before the refusal
            raise self._pause_error()
        self._spend(budget)
        try:
            self._load()
        except Exception:
            self._reset()  # one clean retry: new browser and context
            if self._paused():  # the site refused: a retry would only make it worse
                raise
            try:
                self._load()
            except SiteError:
                self._reset()
                raise
            except Exception as e:
                self._reset()
                raise SiteDown(f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}") from e

    def _home_num(self, city, street, budget=None):
        key = (city, street)
        hit = self._answers.get(key)
        if hit and time.time() - hit[0] < self.answer_ttl:
            return hit[1]
        self._spend(budget)
        answer = self._page.evaluate(_GET_HOME_NUM_JS, {"city": city, "street": street})
        self._answers[key] = (time.time(), answer)
        if self._refusals:  # here, not after a page load: the page may open while getHomeNum is still refused
            self._refusals = 0
            print("dtek-server: сайт ДТЕК знову відповідає", flush=True)
        return answer

    def _lookup(self, address_text, budget=None):
        city_q, street_q, house_q = parse_address(address_text)
        self._ensure_page(budget)
        site = self._site
        city = pick_one(city_q, site["streets"].keys(), "Населений пункт")
        street = pick_one(street_q, site["streets"].get(city, []), "Вулиця")
        return self._lookup_exact(city, street, house_q, budget)

    def _lookup_exact(self, city, street, house_q, budget=None):
        self._ensure_page(budget)
        site = self._site
        try:
            answer = self._home_num(city, street, budget)
            city_answer = self._home_num(city, "", budget)
            today = self._page.evaluate(_KYIV_TODAY_JS)  # browser knows Kyiv time; Windows Python may lack tzdata
        except BudgetExceeded:
            raise  # nothing is wrong with the page
        except Exception as e:
            self._reset()
            text = str(e).splitlines()[0] if str(e) else type(e).__name__
            if refused := re.search(r"getHomeNum: HTTP (?:200|403|429)\b", text):  # 200: not JSON, an anti-bot page
                raise self._refused(refused.group()) from e
            raise (SiteDown if "getHomeNum: timeout" in text else SiteError)(f"Сайт не відповів: {text}") from e
        return build_result(site, today, city, street, answer, city_answer, house_q)
