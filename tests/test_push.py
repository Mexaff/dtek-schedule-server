import contextlib
import copy
import datetime
import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from dtek_server import cek, push
from dtek_server.__main__ import version_report
from dtek_server.app import make_handler
from dtek_server.push import NEWS_TTL, LogSender, Router, Store, TelegramSender, changes, poll_once, snapshot
from dtek_server.site import SiteDown, SiteError, build_result
from tests.test_server import EMERGENCY, HOUSE, SITE


def setUpModule():  # no real seconds between streets
    pause = mock.patch.object(push, "STREET_PAUSE_S", 0)
    pause.start()
    unittest.addModuleCleanup(pause.stop)


def result(site=SITE, house=HOUSE, city=None):
    return build_result(site, "2026-11-27", "м. Дніпро", "вул. Калинова", {"data": {"116": house}},
                        {"data": {"-": city} if city else {}}, "116")


TOMORROW = {**SITE, "days": SITE["days"] + [{"ts": "2", "date": "2026-11-28"}],
            "factData": {**SITE["factData"], "2": {"GPV14.1": {str(k): "yes" for k in range(1, 25)}}}}


NOW = datetime.datetime(2026, 11, 27, 20, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2))).timestamp()


class ChangesTest(unittest.TestCase):
    def test_no_change(self):
        self.assertEqual(changes(snapshot(result()), result())[0], [])

    def test_schedule(self):
        msgs, _ = changes(snapshot(result()), result(TOMORROW), NOW)
        # lives until midnight after 28.11 Kyiv time: 4 h + 24 h from 20:00 on 27.11
        self.assertEqual(msgs, [("schedule", "schedule-2026-11-28", 28 * 3600, "Графік на 28.11",
                                 "Відключень не заплановано")])
        changed = copy.deepcopy(SITE)
        changed["factData"]["1795730400"]["GPV14.1"]["3"] = "no"
        msgs, _ = changes(snapshot(result()), result(changed), NOW)
        self.assertEqual(msgs, [("schedule", "schedule-2026-11-27", 4 * 3600, "Графік змінено на 27.11",
                                 "Без світла: 00:00-03:00")])
        msgs, _ = changes(snapshot(result()), result(changed), NOW + 5 * 3600)  # day already over
        self.assertEqual(msgs[0][2], 60)

    def test_outage_and_city(self):
        outage = {**HOUSE, **EMERGENCY}
        msgs, new = changes(snapshot(result()), result(house=outage, city=EMERGENCY))
        self.assertEqual([m[:4] for m in msgs], [("current", "current", NEWS_TTL, "Відключення за вашою адресою"),
                                                ("city", "city", NEWS_TTL, "По місту: Екстренні відключення")])
        self.assertIn("02:15 28.11.2026", msgs[0][4])
        msgs, _ = changes(new, result(city=EMERGENCY))
        self.assertEqual(msgs, [("current", "current", NEWS_TTL,
                                 "Екстренні відключення (Аварійне без застосування графіку погодинних відключень) завершено",
                                 "м. Дніпро, вул. Калинова, 116")])

    def test_outage_end_title(self):  # заголовок завершення — з причини відключення
        planned = {**HOUSE, "sub_type": "Планові роботи", "end_date": "18:00 28.11.2026", "type": "1"}
        msgs, _ = changes(snapshot(result(house=planned)), result())
        self.assertEqual(msgs[0][3], "Планові ремонтні роботи завершено")
        unknown = {**HOUSE, "end_date": "18:00 28.11.2026"}  # сайт не вказав причину
        msgs, _ = changes(snapshot(result(house=unknown)), result())
        self.assertEqual(msgs[0][3], "Відключення завершено")

    def test_city_emergency_cancelled(self):
        cancel = ("city", "city", NEWS_TTL, "По місту: Екстренні відключення скасовано")
        emergency = snapshot(result(city=EMERGENCY))
        self.assertEqual(changes(emergency, result(city=EMERGENCY))[0], [])
        self.assertEqual(changes(emergency, result())[0], [(*cancel, "Знову діє графік відключень.")])
        planned = {"sub_type": "Планові роботи", "start_date": "", "end_date": "18:00 28.11.2026", "type": "1"}
        self.assertEqual(changes(emergency, result(city=planned))[0], [(*cancel, "Планові роботи, до 18:00 28.11.2026")])
        # house outage was part of the city emergency: one message for both, not "завершено" + "скасовано"
        both = snapshot(result(house={**HOUSE, **EMERGENCY}, city=EMERGENCY))
        self.assertEqual(changes(both, result())[0], [(*cancel, "Знову діє графік відключень.")])
        # an ordinary notice disappearing is not news
        self.assertEqual(changes(snapshot(result(city=planned)), result())[0], [])

    def test_city_only_emergency_start_and_end(self):
        start = ("city", "city", NEWS_TTL, "По місту: Екстренні відключення")
        planned = {"sub_type": "Планові роботи", "start_date": "", "end_date": "18:00 28.11.2026", "type": "1"}
        self.assertEqual(changes(snapshot(result()), result(city=planned))[0], [])  # ordinary notice: no push
        moved = {**EMERGENCY, "end_date": "05:00 28.11.2026"}
        self.assertEqual(changes(snapshot(result(city=EMERGENCY)), result(city=moved))[0], [])  # end time moved: no push
        msgs, _ = changes(snapshot(result(city=planned)), result(city=EMERGENCY))  # ordinary → emergency: start
        self.assertEqual([m[:4] for m in msgs], [start])


class FakeSite:
    def __init__(self):
        self.result, self.calls = result(), []

    def lookup(self, address, budget=None):
        return copy.deepcopy(self.result)

    def lookup_exact(self, city, street, house):
        self.calls.append((city, street, house))
        if isinstance(self.result, Exception):
            raise self.result
        return copy.deepcopy(self.result)

    def status(self):
        return {"browser": "fake"}


class FakeSender:
    def __init__(self, alive=True):
        self.sent, self.alive = [], alive

    def send(self, token, title, body, data, collapse_key, ttl):
        self.sent.append((token, title, data["kind"]))
        return self.alive


class PollTest(unittest.TestCase):
    def test_poll(self):
        site, store, sender = FakeSite(), Store(":memory:"), FakeSender()
        store.add("tok", site.result)
        poll_once(site, store, sender)
        self.assertEqual(sender.sent, [])  # nothing new since subscribing
        self.assertEqual(site.calls, [("м. Дніпро", "вул. Калинова", "116")])
        site.result = result(TOMORROW)
        poll_once(site, store, sender)
        poll_once(site, store, sender)  # state saved: the same news is not pushed twice
        self.assertEqual(sender.sent, [("tok", "Графік на 28.11", "schedule")])

    def test_dead_token_and_site_down(self):
        site, store = FakeSite(), Store(":memory:")
        store.add("tok", site.result)
        site.result = SiteError("антибот")
        poll_once(site, store, FakeSender())
        self.assertEqual(store.count(), 1)
        site.result = result(TOMORROW)
        poll_once(site, store, FakeSender(alive=False))
        self.assertEqual(store.count(), 0)

    def test_one_bad_street_does_not_stop_the_pass(self):  # review 22.12
        class Streets(FakeSite):
            def __init__(self, errors):
                super().__init__()
                self.errors = errors  # street → exception

            def lookup_exact(self, city, street, house):
                self.calls.append(street)
                if street in self.errors:
                    raise self.errors[street]
                return copy.deepcopy(self.result)

        def store_with(*streets):
            store = Store(":memory:")
            for i, s in enumerate(streets):
                store.add(f"t{i}", {**result(), "street": s})
            return store

        site = Streets({"a": SiteError("Неочікувана відповідь getHomeNum")})
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            poll_once(site, store_with("a", "b", "c"), FakeSender())
        self.assertEqual(site.calls, ["a", "b", "c"])  # one bad street: the others are still polled
        self.assertNotIn("перервано", log.getvalue())
        site = Streets({s: SiteError("getHomeNum: HTTP 403") for s in "abc"})
        with contextlib.redirect_stdout(io.StringIO()):
            poll_once(site, store_with("a", "b", "c"), FakeSender())
        self.assertEqual(site.calls, ["a", "b"])  # blocked: stop after two failures in a row
        site = Streets({"a": TimeoutError()})
        with contextlib.redirect_stdout(io.StringIO()):
            poll_once(site, store_with("a", "b"), FakeSender())
        self.assertEqual(site.calls, ["a"])  # stuck browser: stop at once

        def torn(city, street, house):  # ЦЕК answer cut off mid-way must not stop the DTEK subscriptions
            raise http.client.IncompleteRead(b"")
        site, store = Streets({}), store_with("a")
        store.add("c", result(), "cek")
        with contextlib.redirect_stdout(io.StringIO()):
            poll_once(site, store, FakeSender(), torn)
        self.assertEqual(site.calls, ["a"])

    def test_neighbours_on_a_bad_street_do_not_stop_the_pass(self):  # second review 22.12
        site, store, sender = FakeSite(), Store(":memory:"), FakeSender()
        for token, street in (("n1", "вул. Погана"), ("n2", "вул. Погана"), ("n3", "вул. Погана"), ("x", "вул. Інша"), ("y", "вул. Ясна")):
            store.add(token, {**result(), "street": street})
        calls = []

        def lookup_exact(city, street, house):
            calls.append(street)
            if street == "вул. Погана":
                raise SiteError("Неочікувана відповідь getHomeNum: вул. Погана")
            return result(TOMORROW)
        site.lookup_exact = lookup_exact
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            poll_once(site, store, sender)
        self.assertEqual(calls.count("вул. Погана"), 1)  # the answer is the same for the neighbours: not asked again
        self.assertEqual(sorted(t for t, *_ in sender.sent), ["x", "y"])
        self.assertIn("помилка опитування однієї вулиці ДТЕК: SiteError", log.getvalue())
        self.assertNotIn("Погана", log.getvalue())  # no address in the journal

    def test_pause_between_dtek_streets(self):  # fourth review 22.12
        store, events = Store(":memory:"), []
        for i, (street, provider) in enumerate((("а", "dtek"), ("а", "dtek"), ("б", "dtek"), ("в", "dtek"),
                                                ("г", "cek"), ("д", "cek"))):
            store.add(f"t{i}", {**result(), "street": street}, provider)

        def asked(city, street, house):
            events.append(street)
            return result()

        def sleep(seconds):
            events.append(seconds)
            self.assertFalse(store._lock.locked())  # subscribing must work during the pause
        site = FakeSite()
        site.lookup_exact = asked
        with mock.patch.object(push, "STREET_PAUSE_S", 5), mock.patch.object(push.time, "sleep", sleep):
            poll_once(site, store, FakeSender(), asked)
            self.assertEqual(events, ["г", "д", "а", "а", 5, "б", 5, "в"])  # none for ЦЕК, a neighbour, or at the end
            events.clear()
            site.lookup_exact = mock.Mock(side_effect=SiteDown("HTTP 403"))
            with contextlib.redirect_stdout(io.StringIO()):
                poll_once(site, store, FakeSender(), asked)
            self.assertEqual(events, ["г", "д"])  # blocked: the pass is over, nothing to wait for

    def test_block_stops_the_pass_at_once(self):
        site, store = FakeSite(), Store(":memory:")
        for i in range(3):
            store.add(f"t{i}", {**result(), "street": f"вул. {i}"})
        site.result = SiteDown("Сайт не відповів: getHomeNum: HTTP 403")
        with contextlib.redirect_stdout(io.StringIO()) as log:
            poll_once(site, store, FakeSender())
        self.assertEqual(len(site.calls), 1)
        self.assertIn("перервано", log.getvalue())

    def test_subscription_changed_during_the_pass(self):  # second review 22.12
        moved = {**result(), "street": "вул. Нова"}

        def run(change, alive=True, on_send=False):
            store, sender = Store(":memory:"), FakeSender(alive)
            store.add("tok", result())

            class Changing(FakeSite):
                def lookup_exact(self, *where):
                    if not on_send:
                        change(store)
                    return result(TOMORROW)
            if on_send:
                send = sender.send
                sender.send = lambda *a: (change(store), send(*a))[1]
            with contextlib.redirect_stdout(io.StringIO()):
                poll_once(Changing(), store, sender)
            return store, sender.sent
        store, sent = run(lambda s: s.add("tok", moved))
        self.assertEqual((sent, store.get("tok")[1]), ([], "м. Дніпро, вул. Нова, 116"))
        self.assertEqual(store.all()[0][5], snapshot(moved))  # the old address's snapshot is not written over it
        self.assertEqual(run(lambda s: s.remove("tok"))[1], [])  # unsubscribed: no push
        store, sent = run(lambda s: s.add("tok", moved), on_send=True)  # changed while the message was being sent
        self.assertEqual((len(sent), store.all()[0][5]), (1, snapshot(moved)))
        for again in (moved, result()):  # "chat gone", but the user has just subscribed anew (even to the same address)
            store, _ = run(lambda s: s.add("tok", again), alive=False, on_send=True)
            self.assertEqual(store.count(), 1)
        store, _ = run(lambda s: None, alive=False)
        self.assertEqual(store.count(), 0)  # really gone: removed as before

    def poll_log(self, site, store, sender, *args):
        """The "розсилка" lines one pass writes to the journal."""
        with contextlib.redirect_stdout(io.StringIO()) as log:
            poll_once(site, store, sender, *args)
        return [line for line in log.getvalue().splitlines() if "розсилка" in line]

    def test_sent_messages_are_logged(self):
        site, store = FakeSite(), Store(":memory:")
        for token in ("tg:4242", "tg:4343", "phone-token"):
            store.add(token, site.result)
        self.assertEqual(self.poll_log(site, store, FakeSender()), [])  # nothing sent, nothing written
        site.result = {**result(TOMORROW, city=EMERGENCY), "groups": ["GPV14.1", "GPV2.2"]}
        lines = self.poll_log(site, store, FakeSender())
        self.assertEqual(lines, [  # whole lines: no address, token, chat id or message text
            "dtek-server: розсилка: графік 28.11, ДТЕК, черга 14.1, 2.2: Telegram 2, Android 1, помилок 0",
            "dtek-server: розсилка: по місту, ДТЕК, черга 14.1, 2.2: Telegram 2, Android 1, помилок 0"])
        self.assertEqual(self.poll_log(site, store, FakeSender()), [])
        store = Store(":memory:")
        store.add("c", result(), "cek")
        outage = {**result(house={**HOUSE, **EMERGENCY}), "address_notice": "Окремий графік", "groups": ["2.1+6.1"]}
        self.assertEqual(self.poll_log(site, store, FakeSender(), lambda *a: outage), [
            "dtek-server: розсилка: статус за адресою, ЦЕК, черга 2.1+6.1: Telegram 0, Android 1, помилок 0",
            "dtek-server: розсилка: оголошення, ЦЕК, черга 2.1+6.1: Telegram 0, Android 1, помилок 0"])

    def test_failed_messages_are_counted(self):
        site, store, sender = FakeSite(), Store(":memory:"), FakeSender()
        for token in ("a", "gone", "tg:1", "tg:broken"):
            store.add(token, site.result)
        site.result = result(TOMORROW, city=EMERGENCY)  # two messages: the schedule, then the city

        def send(token, title, body, data, key, ttl):
            if token == "tg:broken" and data["kind"] == "city":
                raise RuntimeError("Telegram HTTP 502")
            return token != "gone"
        sender.send = send
        self.assertEqual(self.poll_log(site, store, sender), [
            "dtek-server: розсилка: графік 28.11, ДТЕК, черга 14.1: Telegram 2, Android 1, помилок 1",
            "dtek-server: розсилка: по місту, ДТЕК, черга 14.1: Telegram 1, Android 1, помилок 1"])
        self.assertIsNone(store.get("gone"))
        self.assertEqual({t for t, *_, state in store.all() if state == snapshot(result())}, {"tg:broken"})  # retried

    def test_log_survives_an_interrupted_pass(self):
        store, log = Store(":memory:"), io.StringIO()
        for street in "аб":
            store.add(street, {**result(), "street": street})
        line = "розсилка: графік 28.11, ДТЕК, черга 14.1: Telegram 0, Android 1, помилок 0"
        site = FakeSite()
        site.result = result(TOMORROW)

        def killed(seconds):  # os._exit or SIGTERM here would skip finally: the line must already be out
            self.assertIn(line, log.getvalue())
            raise KeyboardInterrupt
        with mock.patch.object(push.time, "sleep", killed), contextlib.redirect_stdout(log):
            with self.assertRaises(KeyboardInterrupt):
                poll_once(site, store, FakeSender())
        self.assertEqual(log.getvalue().count(line), 1)

        store, log = Store(":memory:"), io.StringIO()  # one street, the second neighbour breaks the pass
        for token in "аб":
            store.add(token, result())
        site.lookup_exact = mock.Mock(side_effect=[result(TOMORROW), KeyboardInterrupt])
        with contextlib.redirect_stdout(log), self.assertRaises(KeyboardInterrupt):
            poll_once(site, store, FakeSender())
        self.assertEqual(log.getvalue().count(line), 1)

    def test_broken_log_does_not_affect_sending(self):
        site, store, sender = FakeSite(), Store(":memory:"), FakeSender()
        store.add("tok", site.result)
        site.result = {**result(TOMORROW), "groups": [None]}  # counting fails
        self.assertEqual(self.poll_log(site, store, sender), [])
        self.assertEqual((len(sender.sent), store.all()[0][5]), (1, snapshot(site.result)))
        site.result = result()  # printing fails
        site.result["schedule"]["today"]["groups"]["GPV14.1"]["off"] = ["00:00-03:00"]
        with mock.patch("builtins.print", side_effect=OSError) as printed:
            poll_once(site, store, sender)
        self.assertEqual((printed.call_count, len(sender.sent), store.all()[0][5]), (1, 2, snapshot(site.result)))

    def test_providers(self):
        site, store, sender = FakeSite(), Store(":memory:"), FakeSender()
        store.add("d", site.result)  # provider defaults to dtek
        store.add("c", site.result, "cek")
        cek_calls = []

        def cek_exact(city, street, house):
            cek_calls.append(house)
            return {**result(TOMORROW), "address_notice": "Адреса є у списку окремого графіка ЦЕК (2 черга)"}

        site.result = SiteError("антибот")  # DTEK down must not stop ЦЕК subscriptions
        poll_once(site, store, sender, cek_exact)
        self.assertEqual(cek_calls, ["116"])
        self.assertEqual(sorted(sender.sent), [("c", "Графік на 28.11", "schedule"),
                                               ("c", "Повідомлення за вашою адресою", "notice")])

    def test_old_database_gets_provider_column(self):
        path = Path(tempfile.mkdtemp()) / "old.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE subs (token TEXT PRIMARY KEY, city TEXT, street TEXT, house TEXT, state TEXT)")
        db.execute("INSERT INTO subs VALUES ('tok', 'м. Дніпро', 'вул. Калинова', '116', ?)", (json.dumps(snapshot(result())),))
        db.commit()
        db.close()
        store = Store(str(path))
        self.assertEqual([row[:2] for row in store.all()], [("tok", "dtek")])
        store._db.close()

    def test_old_database_gets_version_column(self):  # rows from before 1.8 keep NULL = "not updated yet"
        path = Path(tempfile.mkdtemp()) / "old.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE subs (token TEXT PRIMARY KEY, city TEXT, street TEXT, house TEXT, state TEXT, "
                   "provider TEXT NOT NULL DEFAULT 'dtek')")
        db.execute("INSERT INTO subs (token, city, street, house, state) VALUES ('old', 'c', 's', 'h', '{}')")
        db.commit()
        db.close()
        store = Store(str(path))
        store.add("new", result(), version="9")
        self.assertEqual(store.versions(), {None: 1, "9": 1})
        self.assertEqual(version_report(store.versions()).splitlines(),
                         ["versionCode 9: 1", "до 1.8 (підписка ще зі старої версії): 1", "Telegram: 0",
                          "оновились до 1.8+: 1 з 2"])
        store.add("tg:42", result(), version="telegram")  # bot chats: own line, not in «з N»
        self.assertEqual(version_report(store.versions()).splitlines()[-2:], ["Telegram: 1", "оновились до 1.8+: 1 з 2"])
        store._db.close()


class CekTest(unittest.TestCase):
    def test_parsing_self_check(self):
        cek.self_check()  # the site-parsing checks that came with cek.py

    def test_end_of_an_outage_is_not_its_start(self):  # third full review 22.12
        def kinds(*text, houses=()):
            lines = ["📢 Шановні споживачі м. Дніпро‼️", *text, *houses]
            return [n["kind"] for n in cek.parse_address_notices(lines)]
        for text in ("Аварійні роботи завершено, електропостачання відновлено.", "Екстрені відключення скасовано.",
                     "Екстрені відключення скасовано, діють графіки погодинних відключень.",
                     "Аварійні відключення завершились. Дякуємо за розуміння!",
                     "Електропостачання після аварійних відключень відновлено.",
                     "Відключення через аварійні роботи завершено, електропостачання відновлено.",  # fourth review
                     "Відновлено електропостачання, що зникло через аварійне відключення.",
                     "Планове відключення через аварійні роботи завершено, електропостачання відновлено."):
            self.assertEqual(kinds(text), [], text)
            self.assertEqual(kinds(text, houses=["вул. Шинна: 1, 3"]), ["info"], text)  # shown, but not as an outage
        self.assertEqual(kinds("Аварійні роботи завершено,", "електропостачання відновлено."), [])  # a line break inside
        for text in ("Стабілізаційні відключення скасовано, діють екстрені відключення.",
                     "Відключення до завершення аварійних робіт.", "Аварійні роботи буде завершено о 18:00.",
                     "Після завершення аварійних робіт світло з'явиться.", "Завершення аварійних робіт – о 18:00.",
                     "Електропостачання відсутнє через аварійні роботи.",
                     "Подачу електроенергії припинено через аварійні роботи.",
                     "Аварійні роботи завершено, але електропостачання ще не відновлено.",
                     "Аварійні роботи завершено у Дніпрі, у Самарі тривають.", "Екстрені відключення не скасовано.",
                     "Аварійні роботи завершено. Тривають екстрені відключення.",
                     "Планові роботи скасовано через аварійне відключення.",
                     "Планові роботи скасовано внаслідок аварійного відключення.",
                     "Скасовано планові відключення у зв'язку з екстреними.",
                     "Графіки погодинних відключень скасовано через аварійні відключення.",
                     "Стабілізаційні відключення скасовано у зв'язку з екстреними.",
                     "Ремонтні роботи скасовано через аварійні роботи.",
                     "Прийом споживачів скасовано через аварійне відключення.",
                     "Через аварійні роботи прийом споживачів скасовано.",
                     "Застосовано екстрені відключення о 18:00.",
                     "Діють екстрені відключення з 10:00, просимо обмежити споживання."):
            self.assertEqual(kinds(text), ["city"], text)
            self.assertEqual(kinds(text, houses=["вул. Шинна: 1, 3"]), ["emergency"], text)

    def test_time_is_not_a_house_number(self):
        for part, street, houses in (("вул. Шинна:12, 14", "вул. Шинна", "12, 14"), ("вул. Шинна : 12", "вул. Шинна", "12"),
                                     ("вул. 8 Березня: 10-16 (парні)", "вул. 8 Березня", "10-16 (парні)"),
                                     ("пров. Шинний- 1-11", "пров. Шинний", "1-11")):
            self.assertEqual(cek._ADDRESS_PART_RE.match(part).groups(), (street, houses))
        self.assertIsNone(cek._ADDRESS_PART_RE.match("Застосовано екстрені відключення о 18:00."))

    def test_typed_address_variants(self):
        book = {"м. Дніпро": {"вул. Калинова": {"116": "Черга 1.1", "71А": "Черга 2.1"}}}
        with mock.patch.object(cek, "load_locations", lambda: book), mock.patch.object(cek, "schedule_lines", list):
            for query, house in (("м.Дніпро, вул.Калинова, буд. 116", "116"), ("Дніпро, Калинова, 71A", "71А")):
                self.assertEqual(cek.lookup(query)["address"], f"м. Дніпро, вул. Калинова, {house}")


class SubscribeHttpTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite(), self.store, max_subscriptions=2, token_valid=lambda t: t != "junk"))
        self.httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def call(self, method, body, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}/api/subscribe", method=method,
                                     data=json.dumps(body).encode(), headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_subscribe(self):
        status, body = self.call("POST", {"token": "tok", "address": "Дніпро, Калинова, 116"})
        self.assertEqual((status, body["group"], self.store.count()), (200, "GPV14.1", 1))
        self.assertEqual(self.call("POST", {"address": "x"})[0], 400)
        self.assertEqual(self.call("POST", {"token": "tok"})[0], 400)
        self.assertEqual(self.call("DELETE", {"token": "tok"}), (200, {"ok": True, "removed": True}))
        self.assertEqual(self.store.count(), 0)

    def test_version_is_stored(self):
        address = "Дніпро, Калинова, 116"
        self.call("POST", {"token": "a", "address": address})  # an old app: no X-App-Version, unknown key
        self.assertEqual(self.store.versions(), {"невідома": 1})
        self.call("POST", {"token": "a", "address": address}, {"X-App-Version": "9"})  # the same phone after the update
        self.assertEqual(self.store.versions(), {"9": 1})
        self.call("POST", {"token": "junk", "address": address}, {"X-App-Version": "9"})  # not stored → not counted
        self.assertEqual(self.store.versions(), {"9": 1})

    def test_junk_token(self):  # token_valid rejects "junk" in setUp
        # the app reads its schedule from this answer, so it still gets 200 — only the subscription isn't stored
        status, body = self.call("POST", {"token": "junk", "address": "Дніпро, Калинова, 116"})
        self.assertEqual((status, body["group"], self.store.count()), (200, "GPV14.1", 0))

    def test_subscription_ceiling(self):  # max_subscriptions=2 in setUp
        address = "Дніпро, Калинова, 116"
        for token in ("a", "b"):
            self.assertEqual(self.call("POST", {"token": token, "address": address})[0], 200)
        log = io.StringIO()
        with contextlib.redirect_stdout(log):  # over the ceiling: schedule as usual, nothing stored
            answers = [self.call("POST", {"token": t, "address": address}) for t in ("c", "d")]
        self.assertEqual([(s, b["group"]) for s, b in answers], [(200, "GPV14.1")] * 2)
        self.assertEqual(log.getvalue().count("досягнуто ліміт підписок"), 1)  # one line, not one per request
        self.assertEqual(self.call("POST", {"token": "a", "address": address})[0], 200)  # re-subscribing is fine
        self.assertEqual(self.store.count(), 2)

    def test_telegram_only_from_this_machine(self):
        address = "Дніпро, Калинова, 116"
        via_caddy = {"X-Forwarded-For": "203.0.113.5"}
        self.assertEqual(self.call("POST", {"token": "tg:42", "address": address}, via_caddy)[0], 400)
        self.assertEqual(self.call("POST", {"token": "tg:abc", "address": address})[0], 400)  # not a chat id
        status, body = self.call("POST", {"token": "tg:42", "address": address})  # the bot: local, no XFF
        self.assertEqual((status, body["group"], self.store.versions()), (200, "GPV14.1", {"telegram": 1}))
        self.assertEqual(self.call("DELETE", {"token": "tg:42"}, via_caddy)[0], 400)
        self.assertEqual(self.call("DELETE", {"token": "tg:42"}), (200, {"ok": True, "removed": True}))

    def test_bot_checks_its_subscription(self):
        def check(token, headers=None):
            req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}/api/subscribe?"
                                         + urllib.parse.urlencode({"token": token}), headers=headers or {})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, None
        self.assertEqual(check("tg:42"), (200, {"subscribed": False, "address": None, "provider": None}))
        _, posted = self.call("POST", {"token": "tg:42", "address": "Дніпро, Калинова, 116"})
        self.assertEqual(check("tg:42"), (200, {"subscribed": True, "address": posted["address"], "provider": "dtek"}))
        self.assertEqual(check("tg:42", {"X-Forwarded-For": "203.0.113.5"})[0], 404)  # via Caddy: no one else's address
        self.call("POST", {"token": "tok", "address": "Дніпро, Калинова, 116"})
        self.assertEqual(check("tok")[0], 404)  # FCM tokens: not offered


class RouterTest(unittest.TestCase):
    class Rec:
        def __init__(self, ok=True):
            self.sent, self.ok = [], ok

        def send(self, token, *args):
            self.sent.append(token)
            return self.ok

    def test_routes_by_prefix(self):
        fcm, tg = self.Rec(), self.Rec()
        fcm.valid = lambda t: False
        r = Router(fcm, tg)
        r.send("tg:42", "t", "b", {}, "k", 60)
        r.send("fcmtoken", "t", "b", {}, "k", 60)
        self.assertEqual((fcm.sent, tg.sent), (["fcmtoken"], ["tg:42"]))
        self.assertEqual((r.valid("tg:42"), r.valid("fcmtoken")), (True, False))  # tg: never asked to FCM
        self.assertIsNone(Router(LogSender(), tg).valid("fcmtoken"))  # no FCM → don't know → accepted

    def test_dead_chat_removes_subscription(self):
        site, store, fcm = FakeSite(), Store(":memory:"), self.Rec()
        store.add("tg:42", site.result)
        store.add("phone", site.result)
        site.result = result(TOMORROW)
        gone = self.Rec(ok=False)
        gone.last_gone = "Telegram HTTP 403: Forbidden: bot was blocked by the user"
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            poll_once(site, store, Router(fcm, gone))  # chat gone (bot blocked); the phone is fine
        self.assertEqual((fcm.sent, [row[0] for row in store.all()]), (["phone"], ["phone"]))
        self.assertIn("підписку видалено (ДТЕК, tg): Telegram HTTP 403: Forbidden: bot was blocked", log.getvalue())
        self.assertNotIn("42", log.getvalue())  # no chat id in the journal


class TelegramSenderTest(unittest.TestCase):
    def setUp(self):
        f = Path(tempfile.mkdtemp()) / "token"
        f.write_text("123:ABC\n", encoding="utf-8")
        self.store = Store(":memory:")
        self.store.add("tg:42", result())
        self.sender = TelegramSender(f, self.store)
        self.calls, self.next_id, self.hooks = [], 100, []

    def api(self, send_code=200, send_text="", hook_error=None):
        """Fake Bot API: sendMessage answers send_code (200 → a new message_id);
        the bot's /api/changed hook raises hook_error or answers 200."""
        def fake(req, timeout):
            if req.full_url.startswith("http://127.0.0.1:8081/"):
                self.hooks.append((json.loads(req.data), timeout))
                if hook_error:
                    raise hook_error
                answer = io.BytesIO(b"{}")
                answer.status = 200
                return answer
            method = req.full_url.rsplit("/", 1)[1]
            self.calls.append((method, json.loads(req.data)))
            if send_code != 200:
                raise urllib.error.HTTPError(req.full_url, send_code, "x", {}, io.BytesIO(send_text.encode()))
            self.next_id += 1
            return io.BytesIO(json.dumps({"ok": True, "result": {"message_id": self.next_id}}).encode())
        return mock.patch("urllib.request.urlopen", fake)

    def test_send(self):
        with self.api():
            self.assertTrue(self.sender.send("tg:-42", "A<b>", "x & y", {}, "k", 60))
        self.assertEqual(self.calls, [("sendMessage", {"chat_id": "-42", "parse_mode": "HTML",
                                                       "text": "<b>A&lt;b&gt;</b>\nx &amp; y"})])

    def test_previous_message_is_kept(self):
        with self.api():
            self.sender.send("tg:42", "t", "b", {}, "current", 60)
            self.sender.send("tg:42", "t", "b", {}, "schedule-x", 60)
            self.sender.send("tg:42", "t", "b", {}, "current", 60)
        self.assertEqual([c[0] for c in self.calls], ["sendMessage"] * 3)
        # the last id of each kind is recorded, for deleting a wrong mass push by hand
        self.assertEqual(self.store.sent("tg:42"), {"current": 103, "schedule-x": 102})
        self.store.add("tg:42", result())  # re-subscribing (new address) forgets the old messages
        self.assertEqual(self.store.sent("tg:42"), {})

    def test_bot_is_told_after_each_message(self):
        self.sender._hook = None  # no DTEK_BOT_HOOK: nothing is called
        with self.api():
            self.sender.send("tg:-42", "t", "b", {}, "k", 60)
        self.assertEqual(self.hooks, [])
        self.sender._hook = "http://127.0.0.1:8081/api/changed"
        with self.api():
            self.sender.send("tg:-42", "t", "b", {}, "k", 60)
            self.sender.send("tg:-42", "t", "b", {}, "k2", 60)
        self.assertEqual(self.hooks, [({"chat_id": -42, "message_id": 102}, 2), ({"chat_id": -42, "message_id": 103}, 2)])
        log = io.StringIO()
        with contextlib.redirect_stdout(log), self.api(hook_error=urllib.error.URLError("refused")):
            self.assertTrue(self.sender.send("tg:-42", "t", "b", {}, "k", 60))  # bot down: push still counts as sent
            self.assertTrue(self.sender.send("tg:-42", "t", "b", {}, "k", 60))
        self.assertEqual(log.getvalue().count("бот не прийняв"), 1)  # one line an hour
        self.assertNotIn("42", log.getvalue())  # no chat id in the journal
        with self.api(403, "Forbidden: bot was blocked by the user"):  # message not sent → bot not told
            self.sender.send("tg:-42", "t", "b", {}, "k", 60)
        self.assertEqual(len(self.hooks), 4)

    def test_errors(self):
        with self.api(403, "Forbidden: bot was blocked by the user"):
            self.assertFalse(self.sender.send("tg:42", "t", "b", {}, "k", 60))
        with self.api(400, '{"description": "Bad Request: chat not found"}'):
            self.assertFalse(self.sender.send("tg:42", "t", "b", {}, "k", 60))
        with self.api(403, "Forbidden: user is deactivated"):
            self.assertFalse(self.sender.send("tg:42", "t", "b", {}, "k", 60))
        self.assertEqual(self.sender.last_gone, "Telegram HTTP 403: Forbidden: user is deactivated")
        with self.api(403, "Forbidden: bot can't initiate conversation with a user"), self.assertRaises(RuntimeError):
            self.sender.send("tg:42", "t", "b", {}, "k", 60)  # other 403: not a gone chat, keep and retry
        for code in (429, 400, 502):  # keep the subscription; retried next poll
            with self.api(code, "Too Many Requests"), self.assertRaises(RuntimeError) as e:
                self.sender.send("tg:42", "t", "b", {}, "k", 60)
            self.assertNotIn("ABC", str(e.exception))  # the bot token never reaches the journal
        self.assertEqual(self.store.sent("tg:42"), {})


if __name__ == "__main__":
    unittest.main()
