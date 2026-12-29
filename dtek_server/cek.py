"""Графики отключений ЦЕК (ПрАТ «ПЕЕМ «ЦЕК», cek.dp.ua) — тот же формат ответа, что /api/lookup для ДТЕК.

Копия dtek_schedule_v2/cek.py (разбор сайта — без изменений; lookup — серверный:
кэш страницы графиков, киевская дата, полный current, off/maybe). Исправления разбора переносить в обе копии.

Сайт ЦЕК без антибота, поэтому хватает обычных HTTP-запросов (браузер не нужен):
- очередь по адресу — справочник `const locations = {нас. пункт: {вулиця: {будинок: "Черга 5.2"}}}`,
  встроенный в страницу «Визначення черги»;
- график — текст объявлений на странице «Відключення»: «01 ГРУДНЯ … 🔹 Черга 1.1 00:00-01:00 04:30-11:30»
  и отдельные графики для города («📢 … м. ПАВЛОГРАД … 📌 2.2 черга: ✔️ 01:00 - 06:00»).
  Форма «Графік погодинних відключень» на сайте отвечает «відключень немає» на любые даты — её не используем."""

import datetime
import html
import json
import http.client
import re
import threading
import time
import urllib.request

from .address import (MONTHS, AddressError, _cancels, _clauses, _sentences, parse_address, pick_house, pick_one,
                      summarize_day)

SITE = "https://cek.dp.ua"
QUEUE_PAGE = SITE + "/index.php/cpojivaham/pobutovi-spozhyvachi/viznachennya-chergy.html"
SCHEDULE_PAGE = SITE + "/index.php/cpojivaham/vidkliuchennia.html"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
LOCATIONS_TTL = 6 * 3600  # справочник адресов почти не меняется, а страница весит ~0,5 МБ
SCHEDULE_TTL = 60  # страница «Відключення»: одна загрузка на всех, кто спрашивает в течение минуты

_DATE_RE = re.compile(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", re.I)
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})")
# «🔹 Черга 1.1» или «📌 2.2 черга:»; «📌 1 черга за адресами:» (без подочереди) — не график, а список адресов
_QUEUE_RE = re.compile(r"^(?:\W*\s*)?(?:Черга\s+(\d\.\d)|(\d\.\d)\s+черга)\s*:?\s*$", re.I)


class CekError(RuntimeError):
    """kind: 'address' — адрес не найден / обслуживается по графику ДТЭК; 'site' — сеть или сайт."""

    def __init__(self, message, kind="site"):
        super().__init__(message)
        self.kind = kind


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "uk-UA,uk;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as e:  # HTTPException: a torn answer (IncompleteRead)
        raise CekError(f"Сайт ЦЕК недоступний: {type(e).__name__}: {e}") from e


_locations_cache = (0.0, None)


def load_locations():
    global _locations_cache
    if _locations_cache[1] is None or time.time() - _locations_cache[0] > LOCATIONS_TTL:
        m = re.search(r"const locations = (\{.*?\});\s*\n", _get(QUEUE_PAGE), re.S)
        if not m:
            raise CekError("На сторінці «Визначення черги» ЦЕК не знайдено довідник адрес — можливо, сайт змінився")
        _locations_cache = (time.time(), json.loads(m.group(1)))
    return _locations_cache[1]


def parse_queue_field(text):
    """'Черга 2.1 та 6.1' → ['2.1', '6.1']; 'Черга 2' → ['2.1', '2.2']; 'Група 5.1 (АТ "ДТЕК ДЕМ")' → CekError."""
    if "ДТЕК" in text.upper():
        raise CekError(f"Цей будинок відключається за графіком ДТЕК ({text.strip()}). "
                       f"Оберіть постачальника ДТЕК.", "address")
    queues = []
    for q in re.findall(r"\d+(?:\.\d+)?", text):
        queues += [q] if "." in q else [f"{q}.1", f"{q}.2"]
    if not queues:
        raise CekError(f"Не вдалося розпізнати чергу «{text}»", "address")
    return list(dict.fromkeys(queues))


def article_lines(page):
    """HTML страницы «Відключення» → строки текста объявлений."""
    start = page.find("Шановні споживачі!")
    seg = page[start if start >= 0 else 0:]
    seg = re.sub(r"<script.*?</script>|<style.*?</style>", " ", seg, flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", seg)))
    lines = []
    for line in (l.strip() for l in text.splitlines()):
        # после объявлений идут ссылки страницы («ВИЗНАЧЕННЯ ЧЕРГ…», «Адреси… АВАРІЙНІ ВІДКЛЮЧЕННЯ») — не объявления
        if line.startswith(("Отримати інформацію про час", "ВИЗНАЧЕННЯ ЧЕРГ")):
            break
        if line:
            lines.append(line)
    return lines


def split_announcements(lines):
    """Строки страницы → объявления [{'city': 'ДНІПРО' | None, 'lines': [...]}]; новое начинается с «📢» или «Шановні»."""
    anns = []
    for line in lines:
        if line.startswith("📢") or line.startswith("Шановні"):
            city = re.search(r"\bм\.\s*([А-ЯІЇЄҐа-яіїєґ'’ -]+?)\s*(?:‼|,|:|$)", line)
            anns.append({"city": city.group(1).strip().upper() if city else None, "lines": []})
        if anns:
            anns[-1]["lines"].append(line)
    return anns


def _is_separate(text):
    return bool(re.search(r"окрем\w* графік", text, re.I))


def parse_schedule(lines, today):
    """Строки объявлений → [{'date', 'city' (верхний регистр или None), 'separate', 'queues': {'1.1': [(start_min, end_min)]}}].
    separate=True — график только для домов на «окремому графіку» (их списки — в parse_address_notices)."""
    blocks = []
    for ann in split_announcements(lines):
        cur = {"date": None, "city": ann["city"], "separate": _is_separate(" ".join(ann["lines"])), "queues": {}}
        queue = None
        for line in ann["lines"]:
            if cur["date"] is None and (d := _DATE_RE.search(line)):
                day, month = int(d.group(1)), MONTHS[d.group(2).lower()]
                year = today.year + (1 if month < today.month - 6 else -1 if month > today.month + 6 else 0)  # переход года
                try:
                    cur["date"] = datetime.date(year, month, day)
                except ValueError:
                    pass
            if q := _QUEUE_RE.match(line):
                queue = q.group(1) or q.group(2)
                cur["queues"].setdefault(queue, [])
                continue
            if queue and (t := _TIME_RE.search(line)):
                h1, m1, h2, m2 = map(int, t.groups())
                cur["queues"][queue].append((h1 * 60 + m1, h2 * 60 + m2))
            elif queue:
                queue = None  # строка не про время — список интервалов очереди закончился
        if cur["date"] and cur["queues"]:
            blocks.append(cur)
    return blocks


# --- адреса в объявлениях: «вул. Автозаводська : 1-45, 45Б, 64-88 (парні); вул. Ганни Німець: 2, 2А» ---
_STREET_PREFIX_RE = re.compile(
    r"^(вул|вулиця|пров|провулок|пр-т|просп|проспект|пр|бул|бульв|бульвар|пл|площа|проїзд|туп|тупік|тупик|шосе|"
    r"наб|набережна|майдан|узвіз|ж/м|мкр)\.?\s+", re.I)
_ADDRESS_PART_RE = re.compile(r"^(.+?)\s*(?::(?!(?<=\d:)\d\d\b)|-\s|–\s)\s*(\d.*)$")  # «вул. X: 1, 2» или «пров. X- 1-11»; не время «о 18:00»
_RANGE_RE = re.compile(r"^(\d+)\s*[-–]\s*(\d+)\s*(?:\((парні|непарні)\))?$", re.I)
_HOUSE_RE = re.compile(r"^\d+\s*[А-ЯІЇЄҐа-яіїєґA-Za-z]?(?:/\d+)?$")
_SECTION_RE = re.compile(r"^\W*\s*(?:(\d+)\s+черга|черга\s+(\d+))\s+за\s+адресами", re.I)  # «📌 1 черга за адресами:»


def street_key(name):
    """«пр-т. Олександра Поля» и «просп. Олександра Поля» → «олександра поля»."""
    t = re.sub(r"\s+", " ", str(name).lower().replace("’", "'").replace("ʼ", "'")).strip()
    while (s := _STREET_PREFIX_RE.sub("", t, count=1)) != t:
        t = s
    return t


def house_key(h):
    return re.sub(r"\s+", "", str(h).upper())


def parse_houses(text):
    """«1-45, 45Б, 64-88 (парні)» → [('range', 1, 45, None), ('house', '45Б'), ('range', 64, 88, 'парні')]."""
    items = []
    for token in re.split(r",", text):
        token = token.strip(" .;")
        if m := _RANGE_RE.match(token):
            items.append(("range", int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower() or None))
        elif _HOUSE_RE.match(token):
            items.append(("house", house_key(token)))
    return items


def house_matches(house, items):
    h = house_key(house)
    for item in items:
        if item[0] == "house" and item[1] == h:
            return True
        if item[0] == "range" and h.isdigit():
            n, lo, hi, parity = int(h), item[1], item[2], item[3]
            if lo <= n <= hi and (parity is None or (n % 2 == 0) == (parity == "парні")):
                return True
    return False


# «до / після завершення аварійних робіт» — не сообщение об окончании
_END_NOUN_RE = re.compile(r"\b(?:завершенн|закінченн|відновленн|скасуванн|припиненн)\w*", re.I)
# отключения ещё идут, начнутся или света всё ещё нет
_STILL_RE = re.compile(r"(?<!не )\b(?:ді(?:ють|є)|застосовують\w*|трива(?:є|ють)|продовжу\w+|залиша\w+)\b|"
                       r"\bбуд(?:е|уть)\b|\w{2}тим(?:е|уть)(?:ться|ся)?\b|\bне відновлен|\bчастков|\bчастин|\bорієнтовн|"
                       r"припинил\w* подач|знеструм|"
                       # что-то отменили из-за аварии («планові роботи скасовано через аварійне відключення») — она идёт
                       r"скасован.*\b(?:через|[ву]наслідок|зв.язку\s+(?:з|із|зі))\s+(?:\w+\s+){0,3}(?:екстрен|аварійн)|"
                       r"^\W*(?:[ву]\s+)?\b(?:через|[ву]наслідок|зв.язку\s+(?:з|із|зі))\s+(?:\w+\s+){0,3}(?:екстрен|аварійн).*скасован|"
                       r"(?:подач|постачан|електроенергі|світл|живлен|напруг).*(?:припинен|зупинен|відсутн|\bнема)|"
                       r"(?:припинен|зупинен|відсутн|\bнема).*(?:подач|постачан|електроенергі|світл|живлен|напруг)", re.I)
_RESTORED_RE = re.compile(r"(?:подач|постачан|живлен|світл)\w*\b.*\bвідновлен|\bвідновлен\w*\b.*(?:подач|постачан|живлен|світл)", re.I)


def _ended(text):
    """Объявление только об окончании экстренных или аварийных отключений: «Аварійні роботи завершено, …відновлено».
    При любом сомнении False: такое объявление считается действующим."""
    ended = False
    for s in _sentences(re.sub(r"\n(?=[а-яіїєґ])", " ", text)):
        s = _END_NOUN_RE.sub(" ", s)
        if any(_STILL_RE.search(c) and not re.search("графік|стабілізац|погодинн", c, re.I) for c in _clauses(s)):
            return False
        over = _cancels(s) is True or bool(_RESTORED_RE.search(s))
        if re.search("екстрен|аварійн", s, re.I) and not over:
            return False
        ended |= over
    return ended


def parse_address_notices(lines):
    """Объявления со списками адресов и общегородские сообщения.
    → [{'city', 'kind': 'emergency' | 'separate' | 'info' | 'city', 'text', 'entries': [(street_key, section, items)]}]"""
    notices = []
    for ann in split_announcements(lines):
        text_lines, entries, section = [], [], None
        for line in ann["lines"]:
            if m := _SECTION_RE.match(line):
                section = f"{m.group(1) or m.group(2)} черга"
                continue
            parts = [p.strip() for p in line.split(";") if p.strip()]
            found = False
            for part in parts:
                if (m := _ADDRESS_PART_RE.match(part)) and (items := parse_houses(m.group(2))):
                    entries.append((street_key(m.group(1)), section, items))
                    found = True
                    # хвост после адресов («…, повідомляємо, що сьогодні з 20:00 …») — тоже текст объявления
                    tail = re.split(r",\s*(?=[^\d\s(])", m.group(2), maxsplit=1)
                    if len(tail) > 1:
                        text_lines.append(tail[1])
            if not found:
                text_lines.append(line)
        # заголовок «📢 Шановні споживачі м. Дніпро‼️» — не суть сообщения
        text = "\n".join(l for l in text_lines if not re.match(r"^\W*Шановні\b", l))
        over = _ended(text)
        text = text.replace("\n", " ")
        if any(_QUEUE_RE.match(l) for l in ann["lines"]):
            continue  # объявление с графиком — его разбирает parse_schedule
        if entries:
            kind = ("separate" if _is_separate(text) else
                    "emergency" if re.search(r"екстрен|аварійн", text, re.I) and not over else "info")
        elif ann["city"] and not over and re.search(r"екстрен|аварійн|припинил\w* подач|знеструм|відсутн\w* електро", text, re.I):
            kind = "city"
        else:
            continue
        notices.append({"city": ann["city"], "kind": kind, "text": _short(text), "entries": entries})
    return notices


def _short(text, limit=300):
    text = re.sub(r"[📢📌🔹✔️‼️]+", "", text)
    text = re.sub(r"\s*за адресами\s*:?", ".", text)  # сами адреса из текста убраны — фраза повисает
    text = re.sub(r"([.!?])\s*\.", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip(" :")
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def notices_for(notices, city, street, house):
    """Объявления, которые касаются адреса: [(notice, sections)] и общегородские для этого города.
    sections — все очереди объявления, где есть дом («2 черга, 3 черга»: ЦЕК бывает указывает дом в двух)."""
    city_up, skey = city.upper(), street_key(street)
    hits, city_wide = [], []
    for n in notices:
        if n["city"] and n["city"] not in city_up:
            continue
        if n["kind"] == "city":
            city_wide.append(n)
            continue
        sections = [section for key, section, items in n["entries"] if key == skey and house_matches(house, items)]
        if sections:
            hits.append((n, ", ".join(dict.fromkeys(s for s in sections if s)) or None))
    return hits, city_wide


def slots_for(intervals):
    """[(start_min, end_min)] → {'1'..'24': yes/no/first/second}, как в данных ДТЕК (час k = (k-1):00–k:00)."""
    off = [False] * 48
    for start, end in intervals:
        end = end if end > start else 24 * 60  # «22:00-24:00» и «23:00-00:00»
        for half in range(start // 30, -(-end // 30)):  # неполные получасы считаем выключенными
            off[min(half, 47)] = True
    return {str(h + 1): {(True, True): "no", (True, False): "first", (False, True): "second"}.get(
        (off[2 * h], off[2 * h + 1]), "yes") for h in range(24)}


def _day(blocks, date, city, queues):
    """Слоты для очередей на дату; приоритет — отдельный график этого города. None — день не опубликован."""
    day_blocks = [b for b in blocks if b["date"] == date and not b["separate"]]
    if not day_blocks:
        return None
    city_up = city.upper()
    ranked = sorted(day_blocks, key=lambda b: 0 if b["city"] and b["city"] in city_up else 1 if not b["city"] else 2)
    intervals, found = [], set()
    for q in queues:
        for b in ranked:
            if b["city"] and b["city"] not in city_up:
                continue  # график другого города
            if q in b["queues"]:
                intervals += b["queues"][q]
                found.add(q)
                break
    if len(found) < len(queues):  # хотя бы одной очереди нет в графике — не утверждаем, что свет есть
        return {"available": False}
    return {"available": True, "slots": slots_for(intervals)}


_schedule_cache = (0.0, None)
_cache_lock = threading.Lock()


def schedule_lines():
    """Text of the «Відключення» page, shared by all lookups for SCHEDULE_TTL (polling many subscriptions = one fetch)."""
    global _schedule_cache
    with _cache_lock:
        if _schedule_cache[1] is None or time.time() - _schedule_cache[0] > SCHEDULE_TTL:
            _schedule_cache = (time.time(), article_lines(_get(SCHEDULE_PAGE)))
        return _schedule_cache[1]


def kyiv_today():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Europe/Kyiv")).date()
    except Exception:  # shortcut: no tzdata (Windows) → fixed UTC+2, so in summer the day flips 1 h late
        return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=2))).date()


def lookup(address_text, today=None):
    """'Місто, Вулиця, Будинок' → the same JSON as /api/lookup for DTEK (plus address_notice, source)."""
    city_q, street_q, house_q = parse_address(address_text)
    with _cache_lock:
        locations = load_locations()
    city = pick_one(city_q, locations.keys(), "Населений пункт")
    street = pick_one(street_q, locations[city].keys(), "Вулиця")
    return lookup_exact(city, street, house_q, today)


def lookup_exact(city, street, house_q, today=None):
    """Names already matched against the ЦЕК address book (stored subscriptions)."""
    with _cache_lock:
        locations = load_locations()
    streets = locations.get(city) or {}
    if street not in streets:
        raise AddressError(f'Адресу "{city}, {street}" більше немає у довіднику ЦЕК')
    house = pick_house(house_q, streets[street].keys())
    label = streets[street][house]
    queues = parse_queue_field(label)

    today = today or kyiv_today()
    lines = schedule_lines()
    blocks = parse_schedule(lines, today)
    hits, city_wide = notices_for(parse_address_notices(lines), city, street, house)

    # same keys as address.current_status() for DTEK; ЦЕК publishes no start/end for these lists
    current = {"outage": False, "type": None, "reason": None, "start": None, "estimated_end": None,
               "emergency": False, "contact_osbb": False}
    notes = []
    for n, section in hits:
        if n["kind"] == "emergency":  # the house is in a list of emergency outages
            reason = re.search(r"[^.!]*?(?:екстрен|аварійн)[^.!:]*", n["text"], re.I)
            current.update(outage=True, type="2", emergency=True,
                           reason=re.sub(r"\s+за адресами\s*$", "", reason.group(0)).strip() if reason else "екстрені відключення")
        elif n["kind"] == "separate":
            # ЦЕК does not publish unambiguous hours for the separate schedule: keep the queue schedule, only warn
            notes.append(f"Адреса є у списку окремого графіка ЦЕК ({section or 'черга не вказана'}): світло можуть "
                         f"вимикати за окремим графіком, а не за графіком вашої черги.")
        elif n["kind"] == "info":
            notes.append(n["text"])

    group = "+".join(queues)
    schedule = {}
    for key, date in (("today", today), ("tomorrow", today + datetime.timedelta(days=1))):
        day = _day(blocks, date, city, queues)
        if day and day["available"]:
            day = {"available": True, **summarize_day(day["slots"]), "slots": day["slots"]}  # off/maybe like DTEK
        schedule[key] = None if day is None else {"date": date.isoformat(), "groups": {group: day}}
    dates = sorted({b["date"] for b in blocks if not b["separate"]})
    city_notice = ({"reason": city_wide[0]["text"], "start": None, "end": None, "emergency": True}
                   if city_wide else None)
    return {
        "address": f"{city}, {street}, {house}",
        "city": city, "street": street, "house": house,
        "group": group,
        "group_name": f"{label.strip()} (ЦЕК)",
        "groups": [group],
        "current": current,
        "emergency": bool(current["emergency"] or city_notice),
        "schedule": schedule,
        "notice": None,
        "city_notice": city_notice,
        "address_notice": " | ".join(notes) or None,  # ЦЕК messages about this very address
        "info_updated": None,
        "schedule_updated": ", ".join(d.strftime("%d.%m") for d in dates) or "графік не опубліковано",
        "source": "cek",
    }


def self_check():
    assert parse_queue_field("Черга 2.1 та 6.1") == ["2.1", "6.1"]
    assert parse_queue_field("Черга 2") == ["2.1", "2.2"]
    assert parse_queue_field("4.1") == ["4.1"]
    try:
        parse_queue_field('Група 5.1 (АТ "ДТЕК ДЕМ")')
        raise AssertionError("ДТЕК group must be rejected")
    except CekError as e:
        assert e.kind == "address"
    s = slots_for([(0, 60), (4 * 60 + 30, 11 * 60 + 30), (22 * 60, 24 * 60)])
    assert (s["1"], s["4"], s["5"], s["11"], s["12"], s["13"], s["23"], s["24"]) == \
        ("no", "yes", "second", "no", "first", "yes", "no", "no")
    lines = ["Шановні споживачі!", "📢 Шановні мешканці м. ПАВЛОГРАД‼️",
             "ГПВ на 1 ГРУДНЯ для споживачів міста, які тимчасово вимикаються за окремим графіком:",
             "📌 2.2 черга:", "✔️ 01:00 - 06:00", "📌 6.2 черга:", "✔️ 00:00 - 01:00", "Дякуємо за розуміння‼️",
             "📢 Повідомляємо, що за розпорядженням НЕК \"Укренерго\", 01 ГРУДНЯ з 00:00 до 24:00 застосовуватимуться",
             "🔹 Черга 2.2", "00:00-01:00", "🔹 Черга 5.2", "01:00-08:00", "22:00-24:00", "Попереджаємо‼️",
             "📌 1 черга за адресами:", "вул. Автозаводська : 1-45"]
    blocks = parse_schedule(lines, datetime.date(2026, 12, 1))
    assert [(b["city"], b["date"].day, b["separate"], sorted(b["queues"])) for b in blocks] == \
        [("ПАВЛОГРАД", 1, True, ["2.2", "6.2"]), (None, 1, False, ["2.2", "5.2"])], blocks
    d = datetime.date(2026, 12, 1)
    # блок Павлограда — только для домов на окремому графіку; остальным домам города — общий график
    assert _day(blocks, d, "м. Павлоград", ["2.2"])["slots"]["2"] == "yes"
    city_block = parse_schedule(["📢 Шановні мешканці м. ПАВЛОГРАД‼️", "ГПВ на 1 ГРУДНЯ:", "📌 2.2 черга:", "✔️ 01:00 - 06:00"],
                                datetime.date(2026, 12, 1))
    assert _day(city_block + blocks, d, "м. Павлоград", ["2.2"])["slots"]["2"] == "no"  # обычный городской график
    assert _day(blocks, d, "м. Дніпро", ["2.2"])["slots"]["2"] == "yes"     # общий график
    assert _day(blocks, d, "м. Дніпро", ["5.2"])["slots"]["23"] == "no"
    assert _day(blocks, d, "м. Дніпро", ["1.1"]) == {"available": False}   # очереди нет в графике
    assert _day(blocks, datetime.date(2026, 12, 2), "м. Дніпро", ["5.2"]) is None
    assert parse_schedule(["📢 31 ГРУДНЯ", "🔹 Черга 1.1", "00:00-01:00"], datetime.date(2027, 1, 1))[0]["date"].year == 2026

    # адреса в объявлениях
    items = parse_houses("1-45, 45Б, 64-88 (парні), 13-23 (непарні), 19 Г, 3/2")
    assert house_matches("7", items) and house_matches("45б", items) and house_matches("66", items)
    assert not house_matches("65", items) and house_matches("15", items) and not house_matches("14", [items[3]])
    assert house_matches("19г", items) and house_matches("3/2", items) and not house_matches("46", items)
    assert street_key("пр-т. Олександра Поля") == street_key("просп. Олександра Поля") == "олександра поля"
    ann = ["📢 Шановні споживачі м. Дніпро‼️", "Тривають екстрені відключення в мережах суміжного ліцензіата за адресами:",
           "пр-т. Олександра Поля: 82, 82А, 84;", "вул. Вакуленчука: 21А.", "Очікуємо на стабілізацію ситуації.",
           "Шановні мешканці м. ДНІПРО‼️",
           "Повідомляємо, що тимчасово буде застосовано окремий графік погодинних відключень за адресами:",
           "📌 1 черга за адресами:", "вул. Автозаводська : 1-45, 64-88 (парні);", "📌 2 черга за адресами:",
           "вул. Матроська: 39, 41; вул. Шинна: 1, 3", "пров. Енергетичний: 1, 1А;",
           "📌 3 черга за адресами:", "пров. Енергетичний: 1-8;",
           "📢 Шановні споживачі м. ЖОВТІ ВОДИ, які проживають за адресами:", "бульвар Свободи: 43-49 (непарні);",
           "вул. Козацької Слави: 10-16 (парні), повідомляємо, що сьогодні з 20:00 зазначені адреси повертаються до графіка черги 4.1‼️",
           "📢 Шановні споживачі м. ПАВЛОГРАД‼️", "Припинилася подача електроенергії від мереж суміжного ліцензіата.",
           "📢 Шановні споживачі, адреси яких відключаються за графіком АТ \"ДТЕК ДЕМ\"‼️", "група 3.1 - 15 група;"]
    notices = parse_address_notices(ann)
    assert [(n["city"], n["kind"], len(n["entries"])) for n in notices] == \
        [("ДНІПРО", "emergency", 2), ("ДНІПРО", "separate", 5), ("ЖОВТІ ВОДИ", "info", 2), ("ПАВЛОГРАД", "city", 0)], notices
    assert notices_for(notices, "м. Дніпро", "просп. Олександра Поля", "82а")[0][0][0]["kind"] == "emergency"
    hits, _ = notices_for(notices, "м. Дніпро", "вул. Шинна", "3")
    assert [(n["kind"], s) for n, s in hits] == [("separate", "2 черга")]
    hits, _ = notices_for(notices, "м. Дніпро", "пров. Енергетичний", "1")  # дом в двух очередях окремого графіка
    assert [(n["kind"], s) for n, s in hits] == [("separate", "2 черга, 3 черга")]
    assert [s for _, s in notices_for(notices, "м. Дніпро", "пров. Енергетичний", "5")[0]] == ["3 черга"]
    assert notices_for(notices, "м. Дніпро", "вул. Автозаводська", "65")[0] == []      # 64-88 только парні
    assert notices_for(notices, "м. Павлоград", "вул. Шинна", "3") == ([], [notices[3]])  # другой город + общегородское
    assert "повертаються до графіка черги 4.1" in notices[2]["text"]
