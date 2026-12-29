"""Pure helpers: match a free-form address against the site's street list and turn
getHomeNum answers + fact schedule slots into plain data. No network here."""

import datetime
import functools
import re

# Type prefixes the site uses ("м. Дніпро", "вул. Пчілки Олени") and their full-word forms.
_PREFIX_RE = re.compile(
    r"^(м|с|смт|сел|селище|місто|село|вул|вулиця|пров|провулок|просп|проспект|пр|бул|бульв|бульвар|"
    r"пл|площа|шосе|туп|тупик|узвіз|наб|набережна|майдан|мкр|ж/м|проїзд|лінія|алея|в'їзд|дорога|квартал|кв-л)\.?\s+"
)
# «м.Дніпро», «вул.Калинова»: only with the dot, or «Садова» and «Степова» would lose their first letters
_GLUED_PREFIX_RE = re.compile(_PREFIX_RE.pattern.replace(r"\.?\s+", r"\.(?=\S)"), re.I)
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'", "`": "'", "‘": "'"})

EMERGENCY_MARK = "Екстренні відключення"


class AddressError(ValueError):
    pass


def _lower(s):
    return re.sub(r"\s+", " ", str(s).lower().translate(_APOSTROPHES)).strip()


def normalize(s):
    t = _lower(s)
    while True:  # strip stacked prefixes: "м. Дніпро" → "дніпро"
        stripped = _PREFIX_RE.sub("", t, count=1)
        if stripped == t:
            return t
        t = stripped


def parse_address(text):
    """'Дніпро, Пчілки Олени, 5' → (city, street, house). The street itself may contain commas."""
    parts = [p.strip() for p in str(text).split(",") if p.strip()]
    if len(parts) < 3:
        raise AddressError('Адреса має бути у форматі "Місто, Вулиця, Будинок", наприклад "Дніпро, Пчілки Олени, 5"')
    return parts[0], ", ".join(parts[1:-1]), parts[-1]


def pick_one(query, options, what):
    """Verbatim match, then normalized exact, then a unique substring; otherwise AddressError. A query that finds
    nothing is tried again with the space its prefix lacks: «вул.Калинова» → «вул. Калинова»."""
    options = list(options)
    verbatim = [o for o in options if _lower(o) == _lower(query)]
    if len(verbatim) == 1:
        return verbatim[0]
    q = normalize(query)
    exact = [o for o in options if normalize(o) == q]
    if len(exact) == 1:
        return exact[0]
    candidates = exact or [o for o in options if q in normalize(o)]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        spaced = _GLUED_PREFIX_RE.sub(lambda m: m.group() + " ", str(query).strip(), count=1)
        if spaced != str(query).strip():
            return pick_one(spaced, options, what)
        raise AddressError(f'{what} "{query}" не знайдено')
    raise AddressError(f'{what} "{query}" неоднозначна, варіанти: ' + "; ".join(candidates[:20]))


def _norm_house(h):
    return re.sub(r'[\s"«»]', "", str(h).upper().translate(_APOSTROPHES))


# Latin letters that look like Cyrillic ones. Lowercase b and h don't: «71b» may mean 71Б as well as 71В
_LOOKALIKES = str.maketrans("ABCEHIKMOPTXYaceikmoptxy", "АВСЕНІКМОРТХУасеікмортху")


def _typed_house(h):
    """A house number as people type it: «буд. 116», «№116», «71A» with a Latin letter."""
    return _norm_house(re.sub(r"^\s*(?:будинок|буд)?\.?\s*№?", "", str(h), flags=re.I).translate(_LOOKALIKES))


def pick_house(query, houses):
    """The same number as on the site; if there is none, a single house that differs only in the way it is typed."""
    houses = list(houses)
    q = _norm_house(query)
    for h in houses:
        if _norm_house(h) == q:
            return h
    q = _typed_house(query)
    typed = [h for h in houses if q and _typed_house(h) == q]
    if len(typed) == 1:
        return typed[0]
    lead = lambda s: (re.match(r"\d+", s) or [None])[0]  # leading house number, e.g. "71" of "71А"
    similar = [h for h in houses if lead(q) and lead(_norm_house(h)) == lead(q)]
    raise AddressError(f'Будинок "{query}" не знайдено на цій вулиці' + (f", схожі: {', '.join(similar)}" if similar else ""))


# Hour key "1".."24" (hour k = (k-1):00–k:00) → two half-hour states.
_HALVES = {
    "yes": ("on", "on"), "no": ("off", "off"), "first": ("off", "on"), "second": ("on", "off"),
    "maybe": ("maybe", "maybe"), "mfirst": ("maybe", "on"), "msecond": ("on", "maybe"),
}


def _hhmm(half):
    return f"{half // 2:02d}:{'30' if half % 2 else '00'}"


def summarize_day(slots):
    """{'1': 'yes', ...} → {'off': ['04:00-08:00', ...], 'maybe': [...], 'unknown': bool}."""
    states, unknown = [], False
    for k in range(1, 25):
        pair = _HALVES.get((slots or {}).get(str(k)))
        unknown |= pair is None
        states.extend(pair or ("unknown", "unknown"))
    ranges = {"off": [], "maybe": []}
    i = 0
    while i < 48:
        j = i
        while j < 48 and states[j] == states[i]:
            j += 1
        if states[i] in ranges:
            ranges[states[i]].append(f"{_hhmm(i)}-{'24:00' if j == 48 else _hhmm(j)}")
        i = j
    return {**ranges, "unknown": unknown}


def is_emergency(record):
    return EMERGENCY_MARK in str((record or {}).get("sub_type") or "")


def current_status(house):
    """One getHomeNum record → current state at the address."""
    outage = bool(house.get("sub_type") or house.get("start_date") or house.get("end_date"))
    reason = None
    if outage:
        reason = "планові ремонтні роботи" if str(house.get("type")) == "1" else (house.get("sub_type") or None)
    return {
        "outage": outage,
        "type": house.get("type") or None,
        "reason": reason,
        "start": house.get("start_date") or None,
        "estimated_end": house.get("end_date") or None,
        "emergency": is_emergency(house),
        "contact_osbb": bool(house.get("voluntarily")),  # site: ask your OSBB/ЖЕК for the schedule
    }


# --- the popup «Шановні клієнти!» ---
# Free text written by people. The rule: «екстрені» hold for a town only if the text says so plainly; whatever is
# unclear gives None, and the site's own record for the city decides. New wording must fall into None, not into True.

# case endings of town names: «Марганець» → «Марганці», «Нікополь» → «Нікополі», «Тернівка» → «Тернівці»
_ENDINGS = {"", "а", "і", "у", "е", "о", "ь", "я", "ю", "и", "ї", "ом", "ем", "ою", "ею", "ій", "ий", "ої", "ого",
            "ому", "им", "их", "ах", "ях", "ам", "ям", "ець", "ці", "ка", "ки", "ку", "ок", "є", "ьому", "ього"}

_WORD_RE = re.compile(r"\w[\w'’ʼ`-]*")
# capitalised, but neither a town nor a sign of an unknown place
_NOT_PLACES = re.compile(r"(?:укренерго|міненерго|міністерств\w*|кабмін\w*|енергоатом\w*|україн(?:а|и|і|у|ою)|дтек|цек|нек|світл[оа])$")
_ORDINARY = re.compile(  # words that start a sentence; an unlisted one makes the sentence unclear
    r"ді(?:ють|є$)|уваг|шановн|екстрен|аварійн|стабіліз|графік|відключ|застос|запровадж|введен|трива|продовж|"
    r"через|наразі|сьогодн|зараз|тимчасов|внаслід|унаслід|відповідн|згідн|частин|повідомл|нагаду|станом|протягом|"
    r"наказ|команд|нині$|після$|масован|атак|обстріл|ворог|ворож|росі[йї]|оператор|попередн|"
    r"також|просим|інформ|оновлен|ситуац|енергетик|електропостач|споживач|клієнт|всі|усі|вся|уся|скасов|індивід")
_HEDGE_RE = re.compile(r"можлив|\bмож(?:е|уть)\b|ймовірн|\b[ув] разі|якщо|\bкрім\b|окрім|винятк|загроз|ризик|очіку|"
                       r"планує|\bдіял|\bповер(?:та|н)|"
                       # «під час екстрених відключень графіки не діють» explains the rule, it announces nothing;
                       # «під час тривоги / після атаки діють екстрені» does announce
                       r"\b(?:під час|після|на час|на період)\s+(?:\w+\s+){0,2}(?:екстрен|аварійн)(?:их|ого)\b", re.I)
_PART_RE = re.compile(r"\bчастин|\bчастков|\bокрем|\bдеяк|місцями|подекуди|\bнизк|\bкільк", re.I)
_EVERYWHERE_RE = re.compile(r"\b(?:вс|ус)\w+\s+(?:територі\w+\s+)?(?:\w+\s+)?област", re.I)
# a place without a name: «у прифронтових районах», «у місті», «на лівому березі»
_VAGUE_RE = re.compile(r"\b(?:район|громад|міст|місц|населен|сел[іа]\b|берез|центр|північ|півден|півдн|схід|сход|захід|заход)",
                       re.I)

MONTHS = {"січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6, "липня": 7,
          "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12}
# «23.12», «23.12.2026», «23 грудня», the start of «23-25.12»; not the end of a period («до 25.12») nor a time («о 10.12»)
_DATE_RE = re.compile(r"(?<![\d.:])(?<!\bдо )(?<!\bпо )(?<!\bо )(?<!\bоб )(\d{1,2})(?:\s*(?:[-–—]|\bпо\b|\bдо\b)\s*\d{1,2})?"
                      r"(?:\.(\d{2})(?!\d)(?:\.(\d{4}|\d{2})(?!\d))?(?!\s*год)|\s+(" + "|".join(MONTHS) + r"))", re.I)
# «триватимуть до 18:00» goes on already; «з 18:00 триватимуть» does not
_FUTURE_RE = re.compile(r"\bбуд(?:е|уть)\b|\b(?!трива|продовжув)\w{2,}тим(?:е|уть)(?:ться|ся)?\b|"
                        r"\b(?:з|із|зі)\s+\d.*\b(?:трива|продовжува)тим|\b(?:трива|продовжува)тим.*\b(?:з|із|зі)\s+\d|\b(?:роз)?почн(?:е|уть)(?:ться|ся)?\b|"
                        r"\bзапровадять|\bзастосують\b|\bвведуть\b|(?<!\bдо )\b(?:після)?завтра\b", re.I)

_SCHEDULE = r"графік|стабілізац|погодинн"
# «графіки (погодинних відключень) не діють», «без застосування графіків»: says nothing against the outages
_NO_SCHEDULE_RE = re.compile(
    r"\bграфіки?(?:\s+(?!екстрен|аварійн)\w+){0,4}?\s+(?:не\s+\w+|скасован\w*|призупинен\w*|припинен\w*)|"
    r"\b(?:без|замість)\s+(?:застосування\s+)?(?:графік\w*|стабілізаційн\w*|погодинн\w*)(?:\s+погодинн\w*)?(?:\s+відключ\w*)?",
    re.I)
_CANCEL_RE = re.compile(r"скасов|відмінен|(?<!до )завершен|припинен|зупинен|завершил|закінч(?:ил|ен)|\bзнят|не ді(?:ють|є\b)|не застосов|не запровадж|не передбач|"
                        r"\bнема|відсутн", re.I)
_NEGATION_RE = re.compile(r"\bне\b|\bні\b", re.I)
_DOUBLE_NEGATION_RE = re.compile(r"\bне\s+(?:скасов|відмінен|заверш|закінч|припинен|(?:при)?зупинен|знят)", re.I)


def _clauses(s):
    return re.split(r"[,;:]|\s[—–-]\s|\s(?:і|й|та|а|але)\s+(?=ді(?:ють|є)\b)", _NO_SCHEDULE_RE.sub(" ", s))


def _cancels(s):
    """Does the sentence call the outages off? True / False / None (unclear). Judged clause by clause: «графіки не
    діють» confirms emergency outages, «екстрені відключення не застосовуються» cancels them."""
    cancelled = unclear = acting = False
    for c in _clauses(s):
        about_schedule = re.search(_SCHEDULE, c, re.I)
        about_outage = re.search(r"екстрен|аварійн", c, re.I)
        if not (_CANCEL_RE.search(c) or _NEGATION_RE.search(c)):
            acting |= bool(re.search(r"\bді(?:ють|є)\b", c, re.I)) and not about_schedule
        elif about_schedule and not about_outage:
            continue
        elif (about_schedule or _DOUBLE_NEGATION_RE.search(c) or not _CANCEL_RE.search(c)
              or not (about_outage or re.search("відключ", c, re.I))
              or re.search(r"(?<!не )\bді(?:ють|є)\b", c, re.I)):  # «після завершення тривоги діють екстрені»
            unclear = True
        else:
            cancelled = True
    if cancelled:
        return None if acting else True  # «у Нікополі скасовано, у Марганці діють»
    return None if unclear else False


def _date(m, today):
    """A _DATE_RE match → date, or None if there is no such day («14.30»). Without a year: the nearest one."""
    day, month, year = int(m[1]), int(m[2] or MONTHS[m[4].lower()]), m[3]
    found = []
    for y in [int(year) % 100 + 2000] if year else (today.year - 1, today.year, today.year + 1):
        try:
            found.append(datetime.date(y, month, day))
        except ValueError:
            pass
    return min(found, key=lambda d: abs(d - today), default=None)


def _not_yet(s, today):
    """Is the sentence about outages that have not begun: «з 18:00 діятимуть …», «з 23.12 діють …» on 22.12?"""
    for c in _clauses(re.sub(r"(\d):(\d\d)", r"\1.\2", s)):  # «18:00» is not two clauses
        about_outage = re.search(r"екстрен|аварійн", c, re.I)
        # «діють екстрені, графіки не застосовуватимуться», «…, про зміни буде повідомлено» are in effect now
        aside = re.search(_SCHEDULE + r"|повідомл|інформ|оприлюдн|світл|постачан", c, re.I) and not about_outage
        if _FUTURE_RE.search(c) and not aside and not re.search(r"\bсьогодні\b.*\bзавтра\b", c, re.I):
            return True
    dates = [d for m in _DATE_RE.finditer(re.sub(r"\s+", " ", s)) if (d := _date(m, today))]
    return bool(dates) and min(dates) > today


@functools.lru_cache(maxsize=4096)
def _town_words(name):
    return tuple(_WORD_RE.findall(normalize(re.sub(r"^с-ще\s+", "", _lower(name)))))


def _same_word(a, b):
    """The same name, declined or not: a common stem of 4+ letters, and the rest of each word is a case ending.
    Looser stem rules matched ordinary words to village names («Через» ~ «с. Червоне», «Нові» ~ «с. Нове»)."""
    p = 0
    while p < min(len(a), len(b)) and a[p] == b[p]:
        p += 1
    return a == b or (p >= 4 and a[p:] in _ENDINGS and b[p:] in _ENDINGS)


def _sentences(notice):
    # a dot after «м.», «с.», «смт.», «сел.» is an abbreviation, and one before a digit is inside «14.30», «17.12»;
    # «…, для решти області …» is a statement of its own
    return [s.strip() for s in re.split(r"(?<!\bм)(?<!\bс)(?<!\bсмт)(?<!\bсел)[.!]+(?!\d)|\n+|"
                                        r"[,;]\s*(?=(?:а\s+|та\s+)?(?:для|у|в|по|на)\s+решт)", str(notice)) if s.strip()]


def _places(s, city, known):
    """(this city is named, another town is named, some name is not in the site's list). known empty → any «м. X»
    counts as a town."""
    s = re.sub(r"Дніпровськ\w+\s+електромереж\w*", " ", s)  # the company, not a place
    found = list(_WORD_RE.finditer(s))
    words = [_lower(m.group()) for m in found]
    capital = [m.group()[0].isupper() for m in found]

    def fits(name, i):
        name = _town_words(name)
        return len(name) if name and len(name) <= len(words) - i and all(
            capital[i + j] and _same_word(words[i + j], w) for j, w in enumerate(name)) else 0

    named = other = unknown = False
    i = 0
    while i < len(words):
        w, following = words[i], words[i + 1] if i + 1 < len(words) else ""
        if not capital[i] or _NOT_PLACES.match(w):
            i += 1
            continue
        if w.startswith("дніпропетровщин") or w.startswith("дніпропетровськ") and following.startswith("област"):
            i += 1
            continue  # the whole region
        prefixed = i > 0 and words[i - 1] in ("м", "с", "смт", "сел") and s[found[i - 1].end()] == "."
        district = len(w) > 3 and not _ORDINARY.match(w) and re.match(r"(?:район|р-н|громад|област|тг$)", following)  # «Дніпровський район» is not «с. Дніпровське»
        length = 0 if district else max((fits(k, i) for k in (city, *known)), default=0)
        if length:
            if fits(city, i) == length:
                named = True
            else:
                other = True
            i += length
            continue
        if prefixed and not known:
            other = True
            while i + 1 < len(words) and capital[i + 1]:
                i += 1  # the rest of «м. Кривий Ріг»
        elif prefixed or district or (len(w) > 3 and not _ORDINARY.match(w)):
            unknown = True
        i += 1
    return named, other, unknown


def _scope(s, city, known, part_ok):
    """Who a popup sentence is about: True — this city; False — only other towns; "all" — the whole region: said so,
    or no place mentioned at all; None — unclear. part_ok: «частина м. Дніпро» counts as Дніпро."""
    if _HEDGE_RE.search(s) or (_PART_RE.search(s) and not part_ok):
        return None
    named, other, unknown = _places(s, city, known)
    if named:
        return True
    if unknown:
        return None
    if _EVERYWHERE_RE.search(s):
        return "all"
    if other:
        return False
    # «Екстрені відключення діють:» + a list on the next lines; «телефон екстреної служби»
    if s[-1] in ":,-–—" or not re.search("відключ", s, re.I) or (_VAGUE_RE.search(s) and not part_ok):
        return None
    return "all"


def _sentences_for(notice, city, pattern, known, today, part_ok=False):
    """(verdict, sentences) among the popup sentences matching pattern: (True, […]) — they name this city or, if none
    does, cover the whole region; (None, []) — unclear; (False, []) — about other towns only, or there are none."""
    sentences = _sentences(notice)
    today = today or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=2))).date()
    about = [s for s in sentences if re.search(pattern, s, re.I)]
    # «Діють екстрені. Завтра також діятимуть екстрені»: what is to come says nothing about now
    now = [s for s in about if not _not_yet(s, today)]
    if about and not now:
        return None, []
    scopes = [(_scope(s, city, known, part_ok), s) for s in now]
    if here := [s for scope, s in scopes if scope is True]:
        return True, here
    region = [s for scope, s in scopes if scope == "all"]
    # «для решти області» does not cover a town that another sentence speaks about
    rest = any(re.search("решт", s, re.I) for s in region) and any(_places(s, city, known)[0] for s in sentences)
    if rest or any(scope is None for scope, _ in scopes):
        return None, []
    return bool(region), region


def popup_accidents(notice, city, known=(), today=None):
    """Popup sentence about аварійні відключення that concerns this city, or None. Unlike екстрені, the schedules
    still hold; some addresses may just be cut off outside them. Example: «Частина м. Дніпро та Дніпровський район,
    м. Марганець - аварійні відключення.» → Дніпро and Марганець: that sentence; Павлоград: None.
    known: the site's settlement names, to recognise towns named without «м.». today: the date in Kyiv."""
    if not notice:
        return None
    _, found = _sentences_for(notice, city, r"аварійн\w*\s+відключ", known, today, part_ok=True)
    return found[0] if found and _cancels(found[0]) is False else None


def popup_emergency(notice, city, known=(), today=None):
    """Popup «Шановні клієнти!» → (True/False, sentence): are emergency outages in effect for this city?
    (None, None) — the popup says nothing about the outage regime, or it is unclear: then the site's per-city record
    decides. Example: «…в м. Марганець діють екстрені відключення. Для решти області діють стабілізаційні
    відключення.» → Марганець True, Дніпро False."""
    if not notice:
        return None, None
    concerns, found = _sentences_for(notice, city, "екстрен", known, today)
    if concerns:
        verdicts = {_cancels(s) for s in found}
        # «Нікополь - екстрені, Дніпро - стабілізаційні»: which town has which is not worth guessing
        mixed = any(re.search("стабілізац|погодинн", c, re.I) and not _CANCEL_RE.search(c)
                    for s in found for c in _clauses(s))
        if verdicts == {True}:
            return False, found[0]
        return (True, found[0]) if verdicts == {False} and not mixed else (None, None)
    if concerns is None:
        return None, None
    if re.search(r"екстрен|стабілізац|графік\w* погодинн", str(notice), re.I):
        return False, None  # the popup describes the regime, and this town is not under emergency outages
    return None, None


def city_notice(record):
    """City-wide record (key "-" of getHomeNum without a street) → notice or None."""
    if not record or not (record.get("sub_type") or record.get("start_date") or record.get("end_date")):
        return None
    return {
        "reason": record.get("sub_type") or None,
        "start": record.get("start_date") or None,
        "end": record.get("end_date") or None,
        "emergency": is_emergency(record),
    }
