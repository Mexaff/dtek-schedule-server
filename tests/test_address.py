import datetime
import unittest

from dtek_server.address import (AddressError, city_notice, current_status, parse_address, pick_house,
                                 pick_one, popup_accidents, popup_emergency, summarize_day)


class AddressTest(unittest.TestCase):
    def test_parse_address(self):
        self.assertEqual(parse_address("Дніпро, Пчілки Олени, 5"), ("Дніпро", "Пчілки Олени", "5"))
        with self.assertRaises(AddressError):
            parse_address("Дніпро 71")

    def test_pick_one(self):
        streets = ["вул. Пчілки", "вул. Пчілки Івана", "вул. Пчілки Олени", "пл. Героїв", "вул. Героїв"]
        self.assertEqual(pick_one("Пчілки Олени", streets, "Вулиця"), "вул. Пчілки Олени")
        self.assertEqual(pick_one("вулиця пчілки олени", streets, "Вулиця"), "вул. Пчілки Олени")
        self.assertEqual(pick_one("Пчілки", streets, "Вулиця"), "вул. Пчілки")
        self.assertEqual(pick_one("Олени", streets, "Вулиця"), "вул. Пчілки Олени")
        self.assertEqual(pick_one("пл. Героїв", streets, "Вулиця"), "пл. Героїв")
        with self.assertRaisesRegex(AddressError, "неоднозначна"):
            pick_one("Героїв", streets, "Вулиця")
        with self.assertRaisesRegex(AddressError, "не знайдено"):
            pick_one("Шевченка", streets, "Вулиця")
        self.assertEqual(pick_one("Дніпро", ["м. Дніпро", "с. Дніпровське"], "Місто"), "м. Дніпро")

    def test_typed_address_variants(self):  # third full review 22.12
        cities = ["м. Дніпро", "м. Кривий Ріг", "с. Дніпровське"]
        for query, city in (("м.Дніпро", "м. Дніпро"), ("М.ДНІПРО", "м. Дніпро"), ("м.Кривий Ріг", "м. Кривий Ріг"),
                            ("с.Дніпровське", "с. Дніпровське")):
            self.assertEqual(pick_one(query, cities, "Місто"), city, query)
        streets = ["вул. Калинова", "пров. Калинова", "вул. Садова", "вул. Степова", "вул. С. Бандери", "вул. Мала Садова"]
        for query, street in (("вул.Калинова", "вул. Калинова"), ("пров.Калинова", "пров. Калинова"),
                              ("вул.Садова", "вул. Садова"), ("Садова", "вул. Садова"), ("Степова", "вул. Степова"),
                              ("вул.С. Бандери", "вул. С. Бандери")):
            self.assertEqual(pick_one(query, streets, "Вулиця"), street, query)
        with self.assertRaises(AddressError):
            pick_one("вулКалинова", streets, "Вулиця")
        for query in ("буд. 116", "буд.116", "буд 116", "Будинок 116", "№116", "№ 116", "буд. №116"):
            self.assertEqual(pick_house(query, ["11", "116", "116А"]), "116", query)
        for query in ("71A", "71a", "буд. 71A", "71 a"):  # Latin
            self.assertEqual(pick_house(query, ["71", "71А", "71Б", "71В"]), "71А", query)
        self.assertEqual(pick_house("71А", ["71A"]), "71A")  # Latin on the site
        # houses that differ only in such a letter stay two houses
        self.assertEqual([pick_house(q, ["71A", "71А"]) for q in ("71A", "71А")], ["71A", "71А"])
        with self.assertRaises(AddressError):
            pick_house("буд. 71A", ["71A", "71А"])
        with self.assertRaises(AddressError) as e:
            pick_house("71b", ["71Б", "71В"])  # either of them may be meant
        self.assertIn("71Б, 71В", str(e.exception))

    def test_pick_house(self):
        self.assertEqual(pick_house("71", ["69", "71", "71А"]), "71")
        self.assertEqual(pick_house("71а", ["69", "71", "71А"]), "71А")
        with self.assertRaisesRegex(AddressError, "схожі: 71, 71А"):
            pick_house("71Б", ["71", "71А", "7"])

    def test_summarize_day(self):
        slots = {str(k): "yes" for k in range(1, 25)}
        slots.update({"5": "no", "6": "no", "7": "first", "11": "second", "12": "no", "20": "maybe", "24": "no"})
        self.assertEqual(summarize_day(slots), {
            "off": ["04:00-06:30", "10:30-12:00", "23:00-24:00"], "maybe": ["19:00-20:00"], "unknown": False})
        self.assertTrue(summarize_day({})["unknown"])

    def test_status(self):
        self.assertFalse(current_status({"sub_type": "", "start_date": "", "end_date": "", "type": ""})["outage"])
        planned = current_status({"type": "1", "sub_type": "x", "start_date": "a", "end_date": "b"})
        self.assertEqual(planned["reason"], "планові ремонтні роботи")
        emergency = {"type": "2", "sub_type": "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)",
                     "start_date": "10:33 27.11.2026", "end_date": "00:00 28.11.2026"}
        self.assertTrue(current_status(emergency)["emergency"])
        self.assertTrue(city_notice(emergency)["emergency"])
        self.assertIsNone(city_notice({"sub_type": "", "start_date": "", "end_date": ""}))

    def test_popup_emergency(self):
        popup = ("За наказом НЕК Укренерго в м. Марганець діють екстрені відключення.\n \n"
                 "Для решти області діють стабілізаційні відключення. Індивідуальні графіки за адресою доступні на сайті.")
        self.assertEqual(popup_emergency(popup, "м. Марганець"),
                         (True, "За наказом НЕК Укренерго в м. Марганець діють екстрені відключення"))
        self.assertEqual(popup_emergency(popup, "м. Дніпро"), (False, None))  # «для решти області» — стабілізаційні
        self.assertEqual(popup_emergency("Увага! Діють екстрені відключення.", "м. Дніпро")[0], True)  # no town → all
        both = "В м. Дніпрі та м. Марганці діють екстрені відключення"  # declined names
        self.assertEqual((popup_emergency(both, "м. Дніпро")[0], popup_emergency(both, "м. Павлоград")[0]), (True, False))
        self.assertFalse(popup_emergency("В м. Дніпро діють екстрені відключення", "м. Дніпрорудне")[0])
        self.assertFalse(popup_emergency("Екстрені відключення скасовано. Діють графіки погодинних відключень.", "м. Дніпро")[0])
        self.assertEqual(popup_emergency(None, "м. Дніпро"), (None, None))
        self.assertEqual(popup_emergency("Сайт працює в штатному режимі", "м. Дніпро"), (None, None))  # says nothing

    def test_popup_accidents(self):
        popup = ("За наказом НЕК Укренерго сьогодні діють стабілізаційні відключення електроенергії. "
                 "Частина м. Дніпро та Дніпровський район, м. Марганець - аварійні відключення.")
        sentence = "Частина м. Дніпро та Дніпровський район, м. Марганець - аварійні відключення"
        self.assertEqual([popup_accidents(popup, c) for c in ("м. Дніпро", "м. Марганець", "м. Павлоград")],
                         [sentence, sentence, None])
        self.assertEqual(popup_emergency(popup, "м. Дніпро"), (False, None))  # аварійні are not екстрені
        self.assertEqual(popup_accidents("Діють аварійні відключення.", "м. Павлоград"), "Діють аварійні відключення")
        self.assertIsNone(popup_accidents("Аварійні відключення в м. Дніпро скасовано.", "м. Дніпро"))
        self.assertIsNone(popup_accidents("Тривають аварійно-відновлювальні роботи.", "м. Дніпро"))  # not outages
        self.assertIsNone(popup_accidents(None, "м. Дніпро"))

    def test_popup_town_without_prefix(self):  # 17.12: «у Нікополі» without «м.» was read as the whole region
        known = ["м. Дніпро", "м. Нікополь", "м. Марганець", "м. Павлоград", "м. Дніпрорудне"]
        popup = ("За наказом НЕК Укренерго у Нікополі діють екстрені відключення світла. Тут графіки не діють.\n"
                 "Для решти області продовжуються стабілізаційні відключення.\n\xa0\n"
                 "Індивідуальні графіки за адресою доступні на сайті.")
        self.assertEqual(popup_emergency(popup, "м. Нікополь", known),
                         (True, "За наказом НЕК Укренерго у Нікополі діють екстрені відключення світла"))
        self.assertEqual(popup_emergency(popup, "м. Дніпро", known), (False, None))
        self.assertTrue(popup_emergency("У Марганці та Нікополі діють екстрені відключення", "м. Марганець", known)[0])
        self.assertFalse(popup_emergency("У Марганці та Нікополі діють екстрені відключення", "м. Дніпро", known)[0])
        self.assertTrue(popup_emergency("За наказом НЕК Укренерго діють екстрені відключення", "м. Дніпро", known)[0])
        accidents = "Частина м. Дніпро та Дніпровський район, м. Марганець - аварійні відключення."
        self.assertEqual([bool(popup_accidents(accidents, c, known)) for c in ("м. Дніпро", "м. Марганець", "м. Павлоград")],
                         [True, True, False])
        self.assertIsNone(popup_accidents("У Нікополі аварійні відключення.", "м. Дніпро", known))

    def test_popup_unclear_places_trust_the_record(self):  # review 22.12: false «екстрені» for everyone
        known = ["м. Дніпро", "м. Нікополь", "м. Марганець", "м. Жовті Води", "м. Кривий Ріг"]
        def regime(text, city):
            return popup_emergency(text, city, known)[0]
        for text in ("У м. Нікополь з 14.30 діють екстрені відключення.", "З 17.12 у Нікополі діють екстрені відключення."):
            self.assertEqual((regime(text, "м. Нікополь"), regime(text, "м. Дніпро")), (True, False))  # no split at «14.30»
        for text in ("У Нікопольському районі діють екстрені відключення.", "У Кривому Розі діють екстрені відключення.",
                     "У Жовтих Водах діють екстрені відключення.", "У м. Кривому Розі діють екстрені відключення.",
                     "Екстрені відключення діють у всій області, крім м. Дніпро.",
                     "У разі погіршення ситуації можливі екстрені відключення."):
            for city in ("м. Дніпро", "м. Нікополь", "м. Кривий Ріг"):
                self.assertIsNone(regime(text, city), (text, city))  # unclear → the site's record decides
        self.assertTrue(regime("За наказом НЕК Укренерго діють екстрені відключення по всій області.", "м. Дніпро"))
        self.assertIsNone(popup_accidents("У Нікопольському районі аварійні відключення.", "м. Дніпро", known))
        known += ["м. Павлоград"]
        for text in ("Нікополь: діють екстрені відключення.", "Нікополь та Марганець - екстрені відключення."):
            self.assertEqual((regime(text, "м. Нікополь"), regime(text, "м. Дніпро")), (True, False), text)
        self.assertTrue(regime("Нікополь та Марганець - екстрені відключення.", "м. Марганець"))
        self.assertTrue(popup_accidents("Марганець: аварійні відключення.", "м. Марганець", known))
        # ordinary words must not pass for villages of the site's list (stem rules once matched these)
        villages = ["с. Червоне", "с. Нове", "с. Вороне", "с. Тихе", "с. Степ", "м. Підгороднє", "м. Кам’янське"]
        self.assertTrue(regime("Через ворожі атаки нові екстрені відключення у Нікополі.", "м. Нікополь"))
        for v in villages[:5]:
            self.assertFalse(popup_emergency("Через ворожі атаки нові екстрені відключення у Нікополі.", v, known + villages)[0], v)
        self.assertTrue(popup_emergency("У Підгородньому та Кам'янському діють екстрені відключення.", "м. Підгороднє", villages)[0])
        self.assertIsNone(popup_accidents("Марганець: аварійні відключення.", "м. Дніпро", known))

    def test_popup_schedules_off_is_not_a_cancel(self):  # «графіки не діють» confirms екстрені, it does not cancel them
        known = ["м. Дніпро", "м. Нікополь"]
        one = "За наказом НЕК Укренерго у Нікополі діють екстрені відключення світла, графіки не діють."
        self.assertEqual([popup_emergency(one, c, known)[0] for c in ("м. Нікополь", "м. Дніпро")], [True, False])
        self.assertTrue(popup_emergency("У Нікополі діють екстрені відключення - графіки скасовано", "м. Нікополь", known)[0])
        self.assertTrue(popup_emergency("У Нікополі екстрені відключення діють до завершення ремонту", "м. Нікополь", known)[0])
        self.assertFalse(popup_emergency("Екстрені відключення у Нікополі скасовано.", "м. Нікополь", known)[0])
        self.assertFalse(popup_emergency("У Нікополі екстрені відключення більше не діють, діють графіки", "м. Нікополь", known)[0])
        self.assertTrue(popup_accidents("У Нікополі аварійні відключення, графіки не діють.", "м. Нікополь", known))
        self.assertIsNone(popup_accidents("Аварійні відключення у Нікополі завершено.", "м. Нікополь", known))

    def test_popup_unclear_is_never_the_whole_region(self):  # second review 22.12
        known = ["м. Дніпро", "м. Нікополь", "м. Марганець", "м. Кривий Ріг", "м. Павлоград", "с. Дніпровське"]

        def regime(text, *cities):
            return [popup_emergency(text, c, known)[0] for c in cities or ("м. Нікополь", "м. Дніпро")]
        for text, town in (("Кривий Ріг - екстрені відключення.", "м. Кривий Ріг"),
                           ("Нікополь та Кривий Ріг - екстрені відключення.", "м. Кривий Ріг"),
                           ("У НІКОПОЛІ діють екстрені відключення.", "м. Нікополь"),
                           ("У м. Нікополь Дніпропетровської області діють екстрені відключення.", "м. Нікополь"),
                           ("У Нікополі діють екстрені відключення, для решти області - стабілізаційні.", "м. Нікополь")):
            self.assertEqual(regime(text, town, "м. Дніпро"), [True, False], text)
        for text in ("Нікопольський район: діють екстрені відключення.", "Дніпровський район: діють екстрені відключення.",
                     "У НІКОПОЛЬСЬКОМУ РАЙОНІ діють екстрені відключення.", "Верхівцеве: діють екстрені відключення.",
                     "Екстрені відключення діють у прифронтових районах.", "Екстрені відключення діють у частині області.",
                     "Екстрені відключення діють:\nНікополь\nМарганець", "Телефон екстреної служби 104.",
                     "Екстрені відключення не плануються.", "Екстрені відключення не скасовано.",
                     "Якщо ситуація погіршиться, діятимуть екстрені відключення.",
                     "Нікополь - екстрені відключення, Дніпро - стабілізаційні."):
            self.assertNotIn(True, regime(text, "м. Дніпро", "м. Павлоград", "с. Дніпровське"), text)
        self.assertEqual(regime("Нікопольський район: діють екстрені відключення."), [None, None])
        for text in ("Екстрені відключення не застосовуються.", "Екстрених відключень немає.",
                     "Екстрені відключення скасовано, діють графіки погодинних відключень.",
                     "Екстрені відключення не діють по всій області."):
            self.assertEqual(regime(text), [False, False], text)
        for text in ("По всій області діють екстрені відключення.", "Екстрені відключення діють на всій території області.",
                     "У Дніпропетровській області діють екстрені відключення.",
                     "За наказом Міненерго та НЕК Укренерго діють екстрені відключення, графіки не діють.",
                     "Діють екстрені відключення без застосування графіків погодинних відключень.",
                     "Діють екстрені відключення і графіки погодинних відключень не діють."):
            self.assertEqual(regime(text), [True, True], text)
        rest = "У Нікополі діють стабілізаційні відключення. Для решти області діють екстрені відключення."
        self.assertEqual(regime(rest), [None, True])  # «решта» is not the town named before
        self.assertEqual(regime("У Нікополі екстрені відключення скасовано, у Марганці діють.", "м. Марганець"), [None])
        self.assertEqual(popup_emergency("У с-ще Сад діють екстрені відключення.", "с-ще Сад", known + ["с-ще Сад"])[0], True)

    def test_popup_not_yet_in_effect(self):  # third full review 22.12
        def regime(text, today):
            return popup_emergency(text, "м. Дніпро", ["м. Дніпро", "м. Нікополь"], datetime.date.fromisoformat(today))[0]
        for text in ("З 18:00 діятимуть екстрені відключення.", "Екстрені відключення будуть діяти з 18:00.",
                     "З 18:00 буде застосовано екстрені відключення.", "З 18:00 почнуться екстрені відключення.",
                     "Діють стабілізаційні відключення, з 18:00 діятимуть екстрені.",
                     "У Дніпрі з 18:00 діятимуть екстрені відключення.", "Завтра діють екстрені відключення.",
                     "З 23.12 діють екстрені відключення.", "З 23.12.2026 діють екстрені відключення.",
                     "З 23 грудня діють екстрені відключення.", "З 23-25.12 діють екстрені відключення.",
                     "З 01.01 діють екстрені відключення."):
            self.assertIsNone(regime(text, "2026-12-22"), text)
        for text in ("З 22.12 діють екстрені відключення.", "З 21.12 діють екстрені відключення.",
                     "З 22 по 25 грудня діють екстрені відключення.", "До 25.12 діють екстрені відключення.",
                     "З 14.30 діють екстрені відключення.", "З 18:00 діють екстрені відключення.",
                     "Сьогодні та завтра діють екстрені відключення.",
                     "Діють екстрені відключення, графіки не застосовуватимуться.",
                     "Діють екстрені відключення, про зміни буде повідомлено додатково."):
            self.assertIs(regime(text, "2026-12-22"), True, text)
        for text, expected in (  # a mention of the future does not call off what is in effect now
                ("Діють екстрені відключення. Завтра також діятимуть екстрені відключення.", True),
                ("Завтра також діятимуть екстрені відключення. Діють екстрені відключення.", True),
                ("Екстрені відключення триватимуть до 18:00.", True),
                ("Екстрені відключення продовжуватимуться до 18:00.", True),
                ("Діють екстрені відключення до завтра.", True),
                ("Діють екстрені відключення. Про скасування екстрених буде повідомлено.", True),
                ("Діють екстрені відключення. З 23.12 у Нікополі діятимуть екстрені відключення.", True),
                ("Завтра діятимуть екстрені відключення. Зараз екстрені не застосовуються.", None),
                ("Завтра діятимуть екстрені відключення. Зараз екстрені відключення не застосовуються.", False),
                ("Діють стабілізаційні відключення. Завтра діятимуть екстрені відключення.", None),
                ("З 18:00 до 22:00 триватимуть екстрені відключення.", None),
                ("Завтра триватимуть екстрені відключення.", None),
                ("Про скасування екстрених буде повідомлено.", None)):
            self.assertIs(regime(text, "2026-12-22"), expected, text)
        self.assertIs(regime("З 23.12 діють екстрені відключення.", "2026-12-23"), True)
        self.assertIs(regime("З 31.12 діють екстрені відключення.", "2027-01-01"), True)  # across the new year
        self.assertIsNone(regime("З 02.01 діють екстрені відключення.", "2026-12-31"))

    def test_popup_third_review(self):  # 22.12
        known = ["м. Дніпро", "м. Нікополь", "м. Марганець"]

        def regime(text):
            return tuple(popup_emergency(text, c, known)[0] for c in ("м. Нікополь", "м. Дніпро"))
        for expected, texts in {
            (True, True): (
                "В області діють екстрені відключення.", "У області діють екстрені відключення.",
                "По області діють екстрені відключення.", "Для області діють екстрені відключення.",
                "Вся область: діють екстрені відключення.", "Нині діють екстрені відключення.",
                "Наказом НЕК Укренерго введено екстрені відключення.",
                "Командою НЕК Укренерго застосовано екстрені відключення.",
                "Після масованої атаки діють екстрені відключення.", "Після атаки діють екстрені відключення.",
                "Ворог атакував енергосистему, діють екстрені відключення.",
                "Російська атака: діють екстрені відключення.",
                "Оператор системи передачі застосував екстрені відключення.",
                "Попередні графіки не діють, діють екстрені відключення.",
                "Попередні графіки скасовано, діють екстрені відключення.",
                "Стабілізаційні відключення завершились, діють екстрені.",
                "Стабілізаційні відключення завершились, діють екстрені відключення.",
                "Стабілізаційні відключення призупинено і діють екстрені відключення.",
                "Під час повітряної тривоги діють екстрені відключення."),
            (False, False): (
                "Екстрені відключення призупинено.", "Екстрені відключення завершились.",
                "Екстрені відключення завершилися.", "Екстрені відключення закінчились.",
                "Екстрені відключення зупинено.", "Екстрені відключення знято.",
                "Екстрені відключення завершились, діють стабілізаційні відключення.",
                "Екстрені відключення завершились і діють графіки погодинних відключень."),
            (None, None): (
                "Екстрені відключення не завершились.", "Екстрені відключення ще не знято.",
                "Під час екстрених відключень графіки не діють.",
                "Після екстрених відключень повертаємось до графіків.",
                "Після завершення тривоги діють екстрені відключення.",
                "Нікопольський район: діють екстрені відключення.", "Верхівцеве: діють екстрені відключення."),
            (True, None): (
                "У м. Нікополь діють екстрені відключення. Під час екстрених відключень графіки не діють.",),
        }.items():
            for text in texts:
                with self.subTest(text):
                    self.assertEqual(regime(text), expected)


if __name__ == "__main__":
    unittest.main()
