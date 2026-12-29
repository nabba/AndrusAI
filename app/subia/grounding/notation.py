"""How people write days and amounts, read the same way everywhere.

A stored figure may only call another one wrong when both are certainly about
the same day and certainly differ. So a day that cannot be read is ``VAGUE``,
not missing, and an amount that may be read in another way is never held against
the other reading.

Infrastructure-level. Not agent-modifiable.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta
from functools import lru_cache

# ── Days ─────────────────────────────────────────────────────────────

VAGUE = "?"      # a day is meant, but it is not clear which
ABOUT = "~"      # stands before a day that is only roughly meant

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun",
           "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
          r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?"
          r"|dec(?:ember)?)\b\.?")
_NUMBERS = ("one", "two", "three", "four", "five",
            "six", "seven", "eight", "nine", "ten")
_WEEKDAY = r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b(?!\.\w)"
_ON_WEEKDAY = rf"(?:{_WEEKDAY},?\s+(?:the\s+)?)?"       # "Thursday, April 14, 2022"


def today() -> date:
    """The day that "today" and "4 years ago" are counted from."""
    return date.today()


def _day(year: str, month: str, day: str) -> str:
    if month[:3].lower() in _MONTHS:
        month = str(_MONTHS.index(month[:3].lower()) + 1)
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return VAGUE


def _years_ago(count: str) -> str:
    years = (int(count) if count.isdigit()
             else _NUMBERS.index(count.lower()) + 1)
    now = today()
    # 28: every month has it, and "years ago" is not meant to the day.
    return ABOUT + now.replace(
        year=now.year - years, day=min(now.day, 28)).isoformat()


_DAY_FORMS: tuple[tuple[re.Pattern, Callable[[re.Match], str]], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), read) for pattern, read in (
        (rf"{_ON_WEEKDAY}\b(\d{{4}})-(\d{{2}})-(\d{{2}})\b", lambda m: _day(m[1], m[2], m[3])),
        (rf"{_ON_WEEKDAY}\b(\d{{1,2}})\.(\d{{1,2}})\.(\d{{4}})\b", lambda m: _day(m[3], m[2], m[1])),
        (rf"{_ON_WEEKDAY}\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b",
         lambda m: _day(m[3], m[1], m[2])),
        (rf"{_ON_WEEKDAY}\b(\d{{1,2}})(?:st|nd|rd|th)?\.?\s+(?:of\s+)?{_MONTH}"
         r",?\s+(\d{4})\b",
         lambda m: _day(m[3], m[2], m[1])),
        (rf"\b{_MONTH},?\s+(\d{{4}})\b", lambda m: _day(m[2], m[1], "1")[:7]),
        (r"\b([qh][1-4])\s*,?\s*(?:of\s+)?(\d{4})\b",
         lambda m: f"{m[2]}-{m[1].lower()}"),
        (r"\b(\d{4})\s*([qh][1-4])\b", lambda m: f"{m[1]}-{m[2].lower()}"),
        (rf"\b(\d{{1,2}}|{'|'.join(_NUMBERS)})\s+years?\s+ago\b",
         lambda m: _years_ago(m[1])),
        # "Now" can also open a sentence, or say when the user found out.
        (r"\b(?:today|tonight|this\s+(?:morning|afternoon|evening)|currently"
         r"|current(?=\s+(?:\w+\s+){0,2}(?:price|value|quote)\b)"
         r"|(?:latest|most\s+recent)(?=\s+(?:\w+\s+){0,2}(?:price|quote)\b)"
         r"|(?:at|as\s+of)\s+(?:the\s+moment|present|now)|right\s+now)\b"
         r"|(?:(?<=\bis\s)|(?<=['’]s\s))now\b"
         r"|(?<=\s)now\b(?=\s*(?:[.;!?)]|$))",
         lambda _: today().isoformat()),
        (r"\byesterday\b",
         lambda _: (today() - timedelta(days=1)).isoformat()),
        (r"\btomorrow\b",
         lambda _: (today() + timedelta(days=1)).isoformat()),
        (rf"\b{_MONTH}\s+\d{{1,2}}\b|\b\d{{1,2}}\s+{_MONTH}"
         rf"|\b(?:in|since|during|by|until|last|this)\s+{_MONTH}"
         r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
         r"|\b(?:last|previous|prior|this|next|past|first|second|third|fourth)\s+"
         r"(?:day|week|month|quarter|half|year|spring|summer|autumn|fall|winter)\b"
         rf"|{_WEEKDAY}|\b[qh][1-4]\b"
         r"|\b(?:days?|weeks?|months?|years?|decades?)\s+"
         r"(?:ago|earlier|before|later|after|from\s+now)\b"
         rf"|\bin\s+(?:an?|a\s+few|several|\d{{1,3}}|{'|'.join(_NUMBERS)})\s+"
         r"(?:day|week|month|quarter|year|decade)s?\b"
         r"|\b(?:the\s+(?:near\s+)?future|soon|year[-\s]end"
         r"|end\s+of\s+the\s+(?:day|week|month|quarter|half|year))\b"
         r"|\bback\s+then\b", lambda _: VAGUE),
        (r"(?<![\d.,])((?:19|20)\d{2})(?![\d%]|[.,]\d)", lambda m: m[1]),
    )
)


def _blank(match: re.Match) -> str:
    return " " * len(match[0])


def _find_days(text: str) -> tuple[list[tuple[int, str, str]], str]:
    found: list[tuple[int, str, str]] = []
    # Not with blanks: "at €0.60 now" is not "at now".
    rest = AMOUNT.sub(lambda m: "§" * len(m[0]) if currency_of(m[0]) else m[0], text)
    for pattern, read in _DAY_FORMS:
        def note(match: re.Match, read: Callable = read) -> str:
            found.append((match.start(), text[slice(*match.span())], read(match)))
            return _blank(match)
        rest = pattern.sub(note, rest)
    return sorted(found), rest


def days_written(text: str) -> list[tuple[int, str, str]]:
    """Every day a text names, in reading order: where it stands, how it is
    written, and which day it is."""
    return _find_days(text or "")[0]


def split_days(text: str) -> tuple[set[str], str]:
    """The days a text names, and the text without them.

    A day is "2022-04-14", a longer time "2022-04", "2022-q3" or "2022".
    """
    written, rest = _find_days(text or "")
    found = {day for _, _, day in written}
    if any(day[0] not in (VAGUE, ABOUT) for day in found):
        # "4 years ago, on April 14, 2022" names one day, not two.
        found = {day for day in found if day[0] != ABOUT}
    return {
        day for day in found
        if not any(other != day and other.startswith(day) for other in found)
    }, rest


def days_in(text: str) -> set[str]:
    """The days a text names."""
    return set(_days_in(text, today()))


# For each of its figures the same long answer is read again.
@lru_cache(maxsize=32)
def _days_in(text: str, _today: date) -> frozenset[str]:
    return frozenset(split_days(text)[0])


# ── Amounts ──────────────────────────────────────────────────────────

CODES = "EUR|USD|GBP|JPY|CHF|SEK|NOK"
_SYMBOLS = {"€": "EUR", "$": "USD", "US$": "USD", "£": "GBP", "¥": "JPY"}
_SIGN = rf"(?:[€$£¥]|(?:{CODES})\b)"
_SCALES = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mln": 1e6, "mio": 1e6,
           "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "mrd": 1e9,
           "mld": 1e9, "b": 1e9, "trillion": 1e12, "trn": 1e12, "tn": 1e12}
_SPACE = "[ \u00a0\u202f]"

SCALE = "thousand|million|billion|trillion|mln|mio|mn|bn|mrd|mld|trn|tn"

# Right before an amount: a dash with a space after it, or in "€5-€7", is none.
MINUS = "[-\u2212\u2013]"

AMOUNT = re.compile(
    rf"""
    (?P<minus>(?<![^\s(])(?:{MINUS}|(?:minus|negative)\s+))?
    # The end of a day: "in 2022 EUR 787 million", "on April 14 €0.60"
    (?!(?:19|20)\d\d\s+{_SIGN}\s*\d)
    (?!\d{{1,2}}\s+{_SIGN}\s*(?!\d{{1,2}}\.\d{{1,2}}\.\d{{4}})
       \d[\d.,]*(?:[.,]\d|\s*(?:{SCALE}|[kmb])\b))
    (?:(?P<before>(?:\b(?-i:[A-Z]{{1,3}}))?[€$£¥]|(?<![\w.,])(?:{CODES}))\s*
          (?P<minus_after>{MINUS})?
       |(?<![\w.,]))
    (?P<number>\d{{1,3}}(?:{_SPACE}\d{{3}})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)*)
    (?:\s*(?P<word>{SCALE})\b
       # A letter after a space can be another word, but not beside a currency.
       |(?:(?(before){_SPACE})|{_SPACE}(?=[kmb]\s*{_SIGN}))?(?P<letter>[kmb])\b)?
    (?:\s*(?P<after>[€$£¥](?!\d)|(?:{CODES})\b))?
    """,
    re.VERBOSE | re.IGNORECASE,
)


def amounts_in(text: str) -> list[re.Match]:
    """Every amount of money in a text, with its currency."""
    return list(_amounts_in(text))


@lru_cache(maxsize=32)
def _amounts_in(text: str) -> tuple[re.Match, ...]:
    return tuple(match for match in AMOUNT.finditer(text) if currency_of(match[0]))


def whole_amount(text: str, span: tuple[int, int]) -> tuple[int, int]:
    """Where the amount that a match lies in starts and ends: that of
    "€787 million", not of "€787"."""
    return next((match.span() for match in AMOUNT.finditer(text)
                 if match.start() < span[1] and match.end() > span[0]), span)


def amount_at(text: str, span: tuple[int, int]) -> str:
    """The whole amount that a match lies in."""
    amount = text[slice(*whole_amount(text, span))]
    return re.sub(r"(?<=[€$£¥])\s+", "", " ".join(amount.split()))


def currency_of(amount: str) -> str:
    """The currency code of an amount, or ""."""
    match = AMOUNT.search(amount)
    sign = (match["before"] or match["after"] or "") if match else ""
    if sign == "sek":
        return ""        # seconds
    return _SYMBOLS.get(sign, sign.upper())


def is_negative(amount: str) -> bool:
    """Whether an amount is written with a minus."""
    match = AMOUNT.search(amount)
    return bool(match and (match["minus"] or match["minus_after"]))


def _readings(amount: str) -> tuple[set[float], set[float]]:
    """The numbers an amount means, and those it could mean instead.

    In English "1.250" is 1.25, but others mean 1250 by it, and with "1,250" it
    is the other way round. "14 250" is one number, but the 14 can belong to
    the words before it. Not in "€14 250", and not in "1 000": nobody writes a
    number "000".
    """
    match = AMOUNT.search(amount)
    if match is None:
        return set(), set()
    scale = _SCALES.get((match["word"] or match["letter"] or "").lower(), 1.0)
    if is_negative(amount):
        scale = -scale
    groups = re.split(_SPACE, match["number"])
    shorter = "" if match["before"] else "".join(groups[1:])
    values = [value * scale for value in _read("".join(groups))]
    others = values[1:]
    if shorter and shorter[0] != "0":
        others += [value * scale for value in _read(shorter)]
    return set(values[:1]), set(others)


def _read(number: str) -> list[float]:
    """The numbers a figure can mean, the English reading first."""
    marks = [char for char in number if char in ".,"]
    if not marks:
        return [float(number)]
    head, last, tail = number.rpartition(marks[-1])
    if len(set(marks)) == 1 and len(marks) > 1:       # 787,000,000
        return [float(number.replace(last, ""))]
    if marks.count(last) > 1:
        return []
    whole = re.sub(r"[.,]", "", head)
    values = [float(f"{whole}.{tail}")]
    if len(marks) == 1 and len(tail) == 3 and len(whole) <= 3 and whole[0] != "0":
        values.insert(0 if last == "," else 1, float(whole + tail))
    return values


def same_amount(one: str, other: str) -> bool | None:
    """Whether two amounts are equal (within 1%). None when that cannot be
    said: unreadable, in different currencies, or equal only if one of them is
    read in another way."""
    currencies = {currency_of(one), currency_of(other)} - {""}
    (left, left_too), (right, right_too) = _readings(one), _readings(other)
    if len(currencies) > 1 or not left or not right:
        return None
    if _any_equal(left, right):
        return True
    return None if _any_equal(left | left_too, right | right_too) else False


def is_same_number(one: str, other: str) -> bool:
    """Whether two amounts are, or can be read as, the very same: "€0.6" and "€0.60"."""
    return len({currency_of(one), currency_of(other)} - {""}) < 2 and bool(
        set().union(*_readings(one)) & set().union(*_readings(other)))


def far_apart(one: str, other: str) -> bool:
    """Whether one amount is more than a thousand times the other. They are
    then no two values of one figure: a total and the profit per share, or
    "€12" for "€12 million"."""
    return any(max(abs(a), abs(b)) > 1000 * min(abs(a), abs(b)) > 0
               for a in _readings(one)[0] for b in _readings(other)[0])


def _any_equal(left: set[float], right: set[float]) -> bool:
    return any(
        a == b or abs(a - b) / max(abs(a), abs(b)) < 0.01
        for a in left for b in right
    )
