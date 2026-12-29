"""Factual-claim extractor (deterministic, hot-path-safe).

Identifies fragments in a draft response that REQUIRE backing evidence
before being sent to a user. The bar is intentionally narrow — we
only flag high-stakes claims (numeric + date OR numeric + source) so
chitchat and paraphrase aren't downgraded to ESCALATE.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum
from functools import lru_cache
from itertools import combinations, groupby, takewhile
from typing import Any, Optional

from .notation import (
    ABOUT, CODES, SCALE, VAGUE, amount_at, amounts_in, days_in, days_written, is_negative,
    split_days, today)


class ClaimKind(str, Enum):
    NUMERIC_PRICE         = "numeric_price"          # currency amount
    NUMERIC_QUANTITY      = "numeric_quantity"       # bare large number with unit
    DATE_ATTRIBUTED_FACT  = "date_attributed_fact"   # "on April 14, 2022, X was Y"
    SOURCE_ATTRIBUTED     = "source_attributed"      # "(Source: X)" / "according to X"


@dataclass
class FactualClaim:
    text: str                    # the matched fragment (≤120 chars)
    kind: ClaimKind
    span: tuple                  # (start, end) in the draft, see without_marks
    normalized_value: str = ""   # e.g. "0.595" or "EUR 0.595"
    attributed_source: str = ""  # e.g. "Nasdaq Baltic" if mentioned
    attributed_date: str = ""    # e.g. "April 14, 2022" if mentioned
    topic_hint: str = ""         # heuristic — e.g. "share_price"
    measure: str = ""            # which figure of that topic, e.g. "revenue"
    subject: str = ""            # whose figure, e.g. "tallink"; "" if unclear
    day: str = ""                # of which day, e.g. "2022-04-14"
    form: str = ""               # of the company, as written: "group"
    form_elsewhere: str = ""     # what is said of that name in another sentence
    is_sure: bool = True         # False when it may be another figure: an average

    def is_high_stakes(self) -> bool:
        """High-stakes = numeric + (date OR source) → must be backed."""
        if self.kind in (ClaimKind.NUMERIC_PRICE, ClaimKind.NUMERIC_QUANTITY):
            return bool(self.attributed_source) or is_dated(self.attributed_date)
        return False


_FULL_DATE = re.compile(r"\d{4}-(?:\d\d-\d\d|[qh]\d)")
_WITH_YEAR = re.compile(r"\d{4}|/\d\d$")


def is_dated(phrase: str) -> bool:
    """Whether a phrase gives a day, quarter or half-year with its year.

    "14.04.2022" and "Q3 2024" do, and so does "14/04/2022", though it is not
    clear which day that is. "In 2022" and "yesterday" do not.
    """
    return bool(_WITH_YEAR.search(phrase)) and any(
        day == VAGUE or _FULL_DATE.fullmatch(day) for day in days_in(phrase))


def date_phrase(phrases: Iterable[tuple[int, str, str]]) -> str:
    """Of the days a text names, the one its figures are about, as written.

    A date comes before "in 2022" or "yesterday". "" when none is clear.
    """
    phrases = list(phrases)
    return next((written for _, written, _ in phrases if is_dated(written)),
                next((written for _, written, day in phrases if day != VAGUE), ""))


# ── Regex patterns (Tier-3 — do not loosen without phase review) ────

# Source attribution: "(Source: X)", "(source: X)", "according to X", "per X data"
_SOURCE_PHRASE = re.compile(
    r"""
    (?:
        \((?:[Ss]ource|[Vv]ia|[Pp]er):\s*([^)]{1,80})\)
        |
        according\s+to\s+([A-Z][\w\s&-]{1,40})
        |
        per\s+([A-Z][\w\s&-]{1,40})\s+data
    )
    """,
    re.VERBOSE,
)

# Topic hints — extend as the system encounters more domains.
_TOPIC_HINTS = (
    (re.compile(r"\b(?:share\s+price|stock\s+price|TAL1T|ticker)\b", re.I), "share_price"),
    (re.compile(r"\b(?:revenue|earnings|EPS|profit|EBITDA)\b", re.I),       "company_financials"),
    (re.compile(r"\b(?:market\s+cap|valuation|raised\s+series)\b", re.I),   "company_valuation"),
    (re.compile(r"\b(?:GDP|unemployment|CPI|inflation)\b", re.I),           "economic_indicator"),
)


def _topic_hint_for(text: str) -> str:
    return next((topic for pat, topic in _TOPIC_HINTS if pat.search(text)), "")


# ── Which figure, whose, and of which day ────────────────────────────

@dataclass(frozen=True)
class Figure:
    """What an amount is the value of."""
    topic: str        # "company_financials"
    measure: str      # which figure of that topic: "net_profit"; "" for a price
    subject: str      # whose: "tallinna_sadam"
    day: str          # "2022-04-14"; see notation.split_days
    form: str = field(default="", compare=False)    # see `same_company`
    form_elsewhere: str = field(default="", compare=False)
    is_sure: bool = True    # False for "€0.65 adjusted": it may be another figure


# With a capital these can be part of a name: "Core Scientific".
_LESS_COMMON = (r"(?:projected|planned|budgeted|preliminary|provisional|restated|recurring|organic"
                r"|annuali[sz]ed|statutory|core|standalone|implied|indicative|theoretical|trailing"
                r"|pro[\s-]forma|non-gaap|like-for-like|weighted|median|minimum|maximum|intraday|(?:un)?diluted"
                r"|underlying|comparable|normali[sz]ed|attributable)")
# With what is joined to them: "split-adjusted", "non-operating".
_QUALIFIER = (r"(?:[^\W\d_]+-)*"
              r"(?:net|gross|operating|adjusted|unadjusted|(?:pre|post|before|after)-tax|average|highest|lowest"
              r"|pre-market|after-hours|record|opening|target|estimated|expected|forecast|consensus"
              rf"|quarterly|annual|yearly|monthly|(?-i:{_LESS_COMMON}))")
_IS_QUALIFIER = re.compile(_QUALIFIER, re.IGNORECASE)
_WITH_A_CAPITAL = re.compile(rf"\b(?!(?-i:[a-z])){_LESS_COMMON}\b", re.IGNORECASE)
_KIND_IN_BRACKETS = re.compile(rf"\(\s*({_QUALIFIER}|{_LESS_COMMON})\s*\)", re.IGNORECASE)
# Between a qualifier and its figure these change nothing: "adjusted closing price".
_PASSED_OVER = frozenset("closing current latest last historical real actual correct"
                         " right old new consolidated total reported final recorded"
                         " ever known".split())
# "Share price target" and "profit before tax" are other figures than "share
# price" and "profit".
_QUALIFIER_AFTER = re.compile(
    r"\s+((?:target|forecast|estimate|guidance|outlook|expectation|change|increase"
    r"|decrease|rise|fall|gain|drop|growth|loss|range|average|high|low|record"
    r"|margin)s?|(?:un)?adjusted|per\s+share|(?:before|after)\s+(?:tax|interest))\b", re.IGNORECASE)
_WORD = re.compile(r"[^\W_][\w&-]*")
_NAME_FOLLOWS = re.compile(r"\s+(?:of|for)\s+(?:the\s+)?", re.IGNORECASE)
_NOT_A_NAME = re.compile(
    rf"""(?:{_QUALIFIER}
        |the|a|an|its|their|our|your|his|her|this|that|these|those|it|i|we|you
        |what|which|how|much|when|was|were|is|are|be|and|or|but|no|not|of|for|in|on|at|as|to|by
        |if|think|see|know|believe|actually|about|tell|me|find|get|show|give|check
        |had|made|posted|reported|recorded|announced|consolidated|total
        |current|currently|historical|historically|latest|last|closing|real|actual|correct|right|old|new
        |yesterday|today|day|week|month|quarter|half|year|period
        |however|meanwhile|also|then|so|yes|hi|hello|ok|sorry|correction|source
        |january|february|march|april|may|june|july|august|september|october|november|december
        |[qh]?\d+
    )""",
    re.VERBOSE | re.IGNORECASE,
)
# "Bank of China", "Bank of the West", "Banco de Chile".
_JOINS_NAMES = frozenset("of the de del della der den des di do du la van von für".split())
# Words a company may be called with or without. Alone they name nobody. A word
# can be added: `name_and_form` finds what was saved with it as part of the name.
_COMPANY_WORDS = frozenset(
    "grupp group as asa ab oy oyj abp plc inc corp corporation ltd limited llc"
    " se sa nv bv ag kg kgaa gmbh lp llp spa holding holdings co company firm stock share".split()
)


# "SoftBank Corp." belongs to "SoftBank Group", and each has a share price.
_FORMS = {"grupp": "group", "holdings": "holding", "corporation": "corp",
          "incorporated": "inc", "limited": "ltd", "company": "co"} | {form: form for form in (
              "group holding co corp inc ltd plc llc lp llp as asa ab oy oyj abp se sa nv bv"
              " ag kg kgaa gmbh spa").split()}
# The rest are legal forms.
_OF_SEVERAL_COMPANIES = frozenset({"group", "holding"})
# In "Acme GmbH & Co. KG" the rest is what its partner is: "Acme GmbH" is another.
_PARTNERSHIPS = frozenset({"kg", "kgaa", "lp", "llp"})


# "Tallink as of April", "Tallink limited its losses". In small letters "as" is
# rarely the form, and "limited" rarely anything else.
_ALSO_A_WORD = re.compile(
    r"as\b(?!\s*(?:$|[^\w\s])|\s+(?:on|is|was|were|has|had|stood|closed|traded"
    r"|reported\s+(?:an?|its))\b)"
    r"|(?:limited|holdings?|incorporated)\s+(?:its|their|his|her|our|this|that|these|those"
    r"|all|any|some|more|new)\b|incorporated\s+in\b|holdings?\s+(?:in|of)\b")


# Before a name: "As Tallink share price was ...", "limited Tallink losses".
_ONLY_A_WORD_BEFORE = re.compile(r"As|as|limited|holdings?|incorporated|(?i:co|company)")


def forms_of(subject: str, text: str) -> set[str]:
    """What stands next to the name of a company in a text: "group_as" for
    "Tallink Grupp AS" and "AS Tallink Grupp". One entry for every way it is
    written there."""
    return set(_forms_in_order(subject, text)) - {""}


def _forms_in_order(subject: str, text: str) -> list[str]:
    """The form at every place where the company is named, "" where it has none."""
    name = r"[\s-]+".join(map(re.escape, subject.split("_")))
    a_form = rf"(?:{'|'.join(_FORMS)})\b(?!-)"
    # "Miele & Co. KG", "Acme (Holdings) Ltd", "Acme Stock Co."
    follows = rf"(?:\s+(?:&\s+|stock\s+(?=co))?{a_form}|\s+\({a_form}\))"
    found = []
    for match in re.finditer(
            rf"\b(?P<first>(?:{a_form}\s+){{0,3}}){name}\b(?P<last>{follows}*)",
            text, re.IGNORECASE):
        after = re.sub(r"\s*(?:(?:the|an?|its)\s+)?", "", text[match.end():], count=1)
        about_a_figure = any(pattern.match(after) for pattern, _ in _TOPIC_HINTS)
        words = takewhile(lambda word: about_a_figure or not _ALSO_A_WORD.match(
            text, match.start("last") + word.start()), re.finditer(r"\w+", match["last"]))
        # "The Tallink company" is no form of it, "Ford Motor Company" is one.
        found.append(full_form(_FORMS.get(word.lower(), "") for word in [
            *(word for word in match["first"].split() if not _ONLY_A_WORD_BEFORE.fullmatch(word)),
            *(word[0] for word in words)] if word != "company"))
    return found


def full_form(forms: Iterable[str]) -> str:
    """All that is known of the form of one company: "group_as"."""
    words = {word for form in forms for word in form.split("_") if word}
    if words & _PARTNERSHIPS:
        words &= _PARTNERSHIPS | _OF_SEVERAL_COMPANIES
    return "_".join(sorted(words, key=lambda word: (word not in _OF_SEVERAL_COMPANIES, word)))


def name_and_form(saved: str) -> tuple[str, str]:
    """The name in the key of a belief, read as one in a text is today: "acme"
    and "bv" for "acme_bv"."""
    words = saved.split("_")
    name = "_".join(word for word in words if word not in _COMPANY_WORDS)
    return (name, full_form(_FORMS.get(word, "") for word in words)) if name else (saved, "")


def same_company(one: str, other: str) -> bool:
    """Whether two forms can be of one company. Without one it can be any, and
    "Acme Co." can be "Acme Co. Ltd.", but "Acme Co. Inc." is not, and "SoftBank
    Group Corp." is not "SoftBank Corp."."""
    if not (one and other):
        return True
    words, others = set(one.split("_")), set(other.split("_"))
    legal, other_legal = words - _OF_SEVERAL_COMPANIES, others - _OF_SEVERAL_COMPANIES
    return words - legal == others - other_legal and (
        legal <= other_legal or other_legal <= legal)


def is_one_company(forms: Iterable[str]) -> bool:
    """Whether all the forms can be of one company."""
    return all(same_company(one, other) for one, other in combinations(set(forms), 2))


# "Apple Inc.", "Enel S.p.A.", "J.P. Morgan", "E.ON", "Novo Nordisk A/S", "Booking.com".
_DOTTED_NAME = re.compile(r"""\b(?:
      (?i:inc|corp|ltd|co|bros|intl|plc|llc)\.
    | (?:[A-Z](?:\.[A-Z]+)+(?![a-z])|S\.p\.A|p\.l\.c)\.?
    | A/S\b
    | [A-Z][\w-]*\.(?:com|net|org|io|ai)\b
    )(?P<whose>['’]s\b)?""", re.VERBOSE)
_COMMA_BEFORE_SUFFIX = re.compile(r",(?=\s(?:Inc|Corp|Ltd|Co|LLC|PLC)\b)")


# "**Tallink**", "_0.65 EUR_", "`adjusted`", "<b>adjusted</b>", "[adjusted](url)".
# Not the star of "€5* 100 shares": it keeps the numbers apart.
_MARKS = re.compile(
    r"(?<![\w*`])[*_`]+|(?<=[^\W_])[*_`]+(?![\w*`])(?!\s\d{3}\b)"
    r"|</?(?:b|i|u|em|strong|code|mark|span)\b[^<>\n]{0,80}>"
    r"|\[(?=[^\[\]\n]{1,80}\]\()|(?<=[^\s\[])\]\([^()\s]{1,300}\)", re.IGNORECASE)
_QUOTED = re.compile(
    r"""(?<!\w)["'“‘]([^\W\d_][^"'“”‘’\n]{0,40})["'”’](?=\W|$|s\b)""")


_JOINED = re.compile(     # "Porsche_AG", "**Porsche**_AG", but not "1_000"
    r"(?<=[^\W\d_])[*`]*_[*_`]*(?=[^\W_])|(?<=\d)[*`]*_[*_`]*(?=[^\W\d_])")


def without_marks(text: str) -> str:
    """The text without Markdown, and without quotes around a few words. A word
    in them is read as any other: "Tallink **adjusted** share price"."""
    return _JOINED.sub(" ", _QUOTED.sub(r"\1", _MARKS.sub("", text)))


def without_dots_in_names(text: str) -> str:
    """The text with "Apple Inc." as "Apple Inc", so that such a dot does not
    end a sentence. Every other letter stays where it is."""
    def plain(match: re.Match) -> str:
        whose = match["whose"] or ""
        name = re.sub(r"[./]", "", match[0].removesuffix(whose))
        if match[0].endswith(".") and _starts_a_sentence(text[match.end():], name):
            name += "."
        # Not four spaces in a row: they are what is left of a day.
        gap = len(match[0]) - len(name + whose)
        return " " * (gap > 2) + name + whose + " " * (gap - (gap > 2))

    return _DOTTED_NAME.sub(plain, _COMMA_BEFORE_SUFFIX.sub(" ", text))


def _starts_a_sentence(text: str, name_before: str) -> bool:
    following = re.match(r"\s+([A-Z][\w-]*)", text)
    if not following:
        return False
    text = text.strip()
    if (re.match(r"[QH][1-4]\b", text) or _IS_QUALIFIER.fullmatch(following[1])
            or following[1].lower() in _COMPANY_WORDS
            or any(pattern.match(text) for pattern, _ in _TOPIC_HINTS)):
        return False        # "Apple Inc. Share Price", "Co. Ltd."
    return (name_before.lower() in _COMPANY_WORDS
            or following[1].lower() in _NAMES_NOBODY
            or bool(_NOT_A_NAME.fullmatch(following[1])))     # not "J.P. Morgan"


# How far around a topic word its company and its qualifiers can be. Reading on
# to the ends of a long text for every one of them would take seconds.
_AROUND = 400
_GAP = re.compile(r"[^\S\n]{5,}")      # four spaces can be what is left of a day


def _just_before(text: str, position: int) -> str:
    near = text[max(0, position - _AROUND):position]
    return _GAP.sub(" " * 4, text[:position])[-_AROUND:] if _GAP.search(near) else near


def _just_after(text: str, position: int) -> str:
    near = text[position:position + _AROUND]
    return _GAP.sub(" " * 4, text[position:])[:_AROUND] if _GAP.search(near) else near


# From its beginning, or a long text takes seconds.
_LONG_CLAUSE = re.compile(rf"(?<![^.,;:!?\n])[^.,;:!?\n]{{{_AROUND},}}")


def _each_word_once(clause: re.Match) -> str:
    """The clause without what is repeated in a row of words that name nobody. So
    the company before a long row of "consolidated" is still near its figure."""
    pieces: list[str] = []
    for names_nobody, row in groupby(
            re.findall(r"\s*\S+\s*", clause[0]),
            key=lambda word: bool(_NOT_A_NAME.fullmatch(word.strip()))):
        if names_nobody:
            row = {word.strip().lower(): word for word in row}.values()
        pieces += row
    return "".join(pieces)


def _mentions(text: str) -> Iterator[tuple[str, str, str, str]]:
    """Topic and measure of every topic word, and the text around it. Twice, with
    another measure, where a qualifier can stand further back than is read."""
    text = _LONG_CLAUSE.sub(_each_word_once, re.sub(
        r"\([^()]*\)", " ", _KIND_IN_BRACKETS.sub(
            lambda kind: f" {kind[1].lower()} ", text or "")))
    for pattern, topic in _TOPIC_HINTS:
        for match in pattern.finditer(text):
            before = _just_before(text, match.start())
            detail = _QUALIFIER_AFTER.match(text, match.end())
            after = _just_after(text, (detail or match).end())
            whose = _name(before, after, False) if _WITH_A_CAPITAL.search(before) else ""
            qualifiers, all_read = _qualifiers_before(before, whose.split("_"))
            for unread in [""] if all_read else ["", "unread"]:
                measure = " ".join((
                    unread, *qualifiers,
                    "" if topic == "share_price" else match[0],
                    detail[1] if detail else ""))
                yield topic, "_".join(measure.lower().split()), before, after


def _qualifiers_before(before: str, whose: list[str]) -> tuple[list[str], bool]:
    """The qualifiers of the figure that follows, also with a company or a word
    like "closing" in between: "adjusted Tallink closing share price". And
    whether that is all of them. The words of ``whose`` name the company."""
    found: list[str] = []
    typed_small = 0     # a company can be, but not two words: "annual report shows"
    before = re.sub(r"\bpro\s+forma\b", "pro-forma", before, flags=re.IGNORECASE)
    *earlier, clause = re.split(r"[.,;:!?()]\s|\n", before)
    for word in reversed(re.findall(r"[^\s/]+", clause)):
        word = re.sub(r"^\W+(?=\w)|(?<=\w)\W+$", "", word)      # "(adjusted)"
        plain = re.sub(r"['’]s?$", "", word)
        if plain.lower() not in whose or not _WITH_A_CAPITAL.fullmatch(plain):
            plain = plain.lower()
        if _IS_QUALIFIER.fullmatch(plain):
            found.insert(0, plain)
        elif plain.lower() in _PASSED_OVER or plain.lower() in _COMPANY_WORDS:
            continue
        elif _NOT_A_NAME.fullmatch(plain) or typed_small and not word[0].isupper():
            break
        elif not word[0].isupper():
            typed_small += 1
    else:
        return found, bool(earlier) or len(before) < _AROUND
    return found, True


def topics_in(text: str) -> set[tuple[str, str]]:
    """The figures a text speaks of, as (topic, measure)."""
    return {(topic, measure) for topic, measure, _, _ in _mentions(text)}


def subjects_in(text: str, *, loose: bool = False) -> set[str]:
    """Whose figures a text speaks of: the names next to the topic words.

    "The Tallink Grupp AS share price" and "share price of Tallink" both name
    "tallink". Names start with a capital; `loose` also takes a word without
    one, for messages people type. That can be any word, so what it finds may
    be looked up, but must not be stored.
    """
    return {_name(before, after, loose)
            for _, _, before, after in _mentions(text)} - {""}


def _name(before: str, after: str, loose: bool) -> str:
    follows = _NAME_FOLLOWS.match(after)
    if follows:
        # Up to the end of the clause, in reading order.
        clause = re.split(r"[.,;:!?\n]", after[follows.end():])[0]
        name = _leading_name(_words(clause), loose)
        if name:
            return name
    clause = re.split(r"[.,;:!?\n]", before)[-1]
    words = _words(clause)[::-1]
    while words and _NOT_A_NAME.fullmatch(words[0]):
        words.pop(0)
    return _leading_name(words, loose, backwards=True,
                         alone=not re.search(r"['’]s\s*\Z", before))


def _words(clause: str) -> list[str]:
    return _WORD.findall(re.sub(r"['’]s\b", "", clause))


def _leading_name(
    words: list[str], loose: bool, backwards: bool = False, alone: bool = False,
) -> str:
    """The name that begins the words. ``alone``: "Core" may be no name."""
    name: list[str] = []
    joining: list[str] = []
    for word in words:
        if name and word in _JOINS_NAMES:
            joining.append(word)
            continue
        if not name and word.lower() in _COMPANY_WORDS:
            continue        # "Tesco plc"
        if not word[0].isupper() or _NOT_A_NAME.fullmatch(word):
            break
        if joining == ["the"] or (joining and word.lower() in _COMPANY_WORDS):
            break
        name += [*joining, word]
        joining = []
    if alone and all(_WITH_A_CAPITAL.fullmatch(word) for word in name) and not any(
            word.lower() in _COMPANY_WORDS for word in words[:len(name) + 1]):
        name = []       # "Preliminary net profit", but not "Median AB net profit"
    if not name and loose:
        typed = [word for word in words if word.lower() not in _COMPANY_WORDS][:1]
        name = [word for word in typed if not _NOT_A_NAME.fullmatch(word)]
    if backwards:
        name.reverse()
    return "_".join(
        part for word in name for part in word.lower().split("_")
        if part and part not in _COMPANY_WORDS)


def named(claim: FactualClaim) -> str:
    """The figure of a claim in words: "Tallink adjusted share price". In an
    answer they tell what a correction of it is about. "" when it is not clear."""
    if not claim.subject:
        return ""
    whose = " ".join(word if word in _JOINS_NAMES else word[0].upper() + word[1:]
                     for word in claim.subject.split("_"))
    words = claim.measure.split("_") if claim.measure else []
    if claim.topic_hint == "share_price":
        before = [word for word in words if _IS_QUALIFIER.fullmatch(word)]
        words = [*before, "share price", *(word for word in words if word not in before)]
    forms = [form.capitalize() if form in _OF_SEVERAL_COMPANIES | {"co", "corp", "inc", "ltd"}
             else form.upper() for form in claim.form.split("_") if form]
    return " ".join([whose, *forms, *words])


def plain_words(text: str) -> str:
    """The text without its days, amounts and topic words."""
    return without_topics(split_days(text)[1])


def without_topics(text: str) -> str:
    for topic_words, _ in _TOPIC_HINTS:
        text = topic_words.sub(" ", text)
    return text


# With a capital at the start of a sentence, or in a day or a currency, and they
# still name nobody.
_NAMES_NOBODY = frozenset(
    "here there let who where answer answers result results note data shares stocks"
    " price prices value figure amount trading market markets session quote exchange"
    " why maybe perhaps probably apparently did does do has have will would can could"
    " all based using should once while exactly only just since until till from after before during"
    " with monday tuesday wednesday thursday friday saturday sunday".split()
) | set(CODES.lower().split("|"))
# What follows the name of whom a sentence is about: "Nordea was", "Nordea: ~",
# "Nordea on ~ closed at". "~" is a day or an amount.
_SAYS_OF_IT = re.compile(r"""
    (?:\ (?:on|in|for|as\ of|by)\ ~)?,?
    (?:\ ?[:(]|\ (?:(?:at|[-–—])\ )?~
      |(?:\ (?:also|then|last|first|\w+ly))?\ (?:is|was|were|has|had|closed?s?|opened|ended
        |finished|traded|trades|stood|stands|costs?|sold|fell|rose|reached|hit|made|earned
        |posted|reported|recorded|announced|paid)\b)
    """, re.VERBOSE | re.IGNORECASE)
_WHERE = re.compile(r"\b(?:in|on|at|from|by|to|via|per)\ (?:the\ )?(?:[A-Z][\w&-]*\ ){0,4}$")
_SOURCE_IN_BRACKETS = re.compile(r"\((?:source|via|per)\b[^()]*\)", re.IGNORECASE)
_GREETING = re.compile(
    r"\A\s*(?:hi|hello|hey|dear|good\s(?:morning|afternoon|evening))"
    r"[\s,]{1,3}[A-Z][\w-]*(?=\s?[,.!])", re.IGNORECASE)


def names_someone(text: str, known: Collection[str], *, as_subject: bool = False) -> bool:
    """Whether a text has a name that is not one of ``known``.

    Any word can open a sentence with a capital. There it only counts if the
    sentence is about it: "Nordea was". With ``as_subject`` that is so for every
    name, and one after "in" or "on" does not count.
    """
    known = {*known, *_NAMES_NOBODY, *_COMPANY_WORDS}
    text = _GREETING.sub(" ", _SOURCE_IN_BRACKETS.sub(" ", text), count=1)
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", plain_words(text)):
        said = " ".join(re.sub(r"\s{4,}", " ~ ", sentence).split())
        for word in re.finditer(r"[^\W\d_][\w&-]*", said):
            if (not word[0][0].isupper() or word[0].lower() in known
                    or _NOT_A_NAME.fullmatch(word[0])):
                continue
            rest = said[word.end():word.end() + 80]
            following = _WORD.match(rest.strip())
            is_about = bool(_SAYS_OF_IT.match(rest) or (
                following and following[0].lower() in _COMPANY_WORDS))
            if as_subject:
                if is_about and not _WHERE.search(said[max(0, word.start() - 80):word.start()]):
                    return True
            elif is_about or word.start() > 0 or re.match(r"['’]s\b", rest):
                return True
    return False


def _is_of_another(subject: str, sentence: str, text: str) -> bool:
    """Whether the amount in a sentence can be of another than ``subject``:
    "Nordea was €9.10", when only the question speaks of Tallink's price."""
    from .correction import SOURCE_WORDS
    known = {*subject.split("_"), *SOURCE_WORDS}
    if subjects_in(sentence):
        return names_someone(sentence, known, as_subject=True)
    # "It was €9.10" can be about anyone named before.
    return names_someone(text, known, as_subject=bool(subjects_in(text)))


def _first_said(found: Iterable[set]) -> Any:
    """What the first text that says something says. "" when none does, None
    when that text says several things."""
    for said in found:
        if said:
            return next(iter(said)) if len(said) == 1 else None
    return ""


_FORECAST = re.compile(
    r"\b(?:will|won['’]t|shall|going\s+to|(?:likely|set|due)\s+to|could|might"
    r"|may\s+(?:be|reach|hit|rise|fall)|expect(?:s|ed)?|forecasts?|predict(?:s|ed)?"
    r"|project(?:s|ed)|anticipate[sd]?|estimate[sd]?|target(?:s|ed)?)\b|['’]ll\b",
    re.IGNORECASE)


# What an amount of a day is compared with: "as expected", "than analysts
# expected".
_COMPARED_WITH_FORECAST = re.compile(
    r"\b(?:as|than|what)\s+(?:[\w’'-]+\s+){0,3}?"
    r"(?:expected|forecast|predicted|projected|anticipated|estimated)\b", re.IGNORECASE)
_CALLED_FORECAST = re.compile(
    r"\s+(?:is|was|were|(?:has|had)\s+been|being)\s+(?:[\w’'-]+\s+){0,2}?"
    r"(?:expected|forecast|predicted|projected|anticipated|estimated?|targeted)\b",
    re.IGNORECASE)


def _is_forecast(text: str, day: str, question: str) -> bool:
    """Whether a text gives a forecast.

    With a day in it, the words before the amount tell: "the price was €0.65,
    which could explain it" is about that day. Without any day, it is in doubt
    as soon as it speaks of the future. When only the question names a day, a
    target is a wrong answer to it, unless it asks for one.
    """
    if not days_in(text):
        return bool(_FORECAST.search(text) and (not day or _FORECAST.search(question)))
    amount = next(iter(amounts_in(text)), None)
    before = _COMPARED_WITH_FORECAST.sub(" ", text[:amount.start()] if amount else text)
    return bool(_FORECAST.search(before)
                or (amount and _CALLED_FORECAST.match(text, amount.end())))


_PER_SHARE = re.compile(r"\s*(?:(?:per|a|each)\s+|/\s*)share\b", re.IGNORECASE)


def is_per_share(text: str, span: tuple[int, int]) -> bool:
    """Whether the amount is said to be for one share: "€0.20 per share"."""
    return bool(_PER_SHARE.match(text, span[1]))


def measures_a_share(measure: str) -> bool:
    """Whether the measure itself is one of a share: "profit per share"."""
    return measure.endswith(("eps", "per_share"))


def for_one_share(figure: Figure) -> Figure:
    """What "profit" is in "profit was €0.20 per share". A price is that anyway."""
    if figure.topic == "share_price" or measures_a_share(figure.measure):
        return figure
    return replace(figure, measure=f"{figure.measure}_per_share")


# What these count adds up over a time. That a year or a quarter is meant is
# clear, and how long the time was that "ended September 30, 2024" is not.
_ADDS_UP = frozenset({"company_financials", "economic_indicator"})
_LENGTH_OF_TIME = re.compile(
    r"\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|several"
    r"|few|past|trailing|rolling)[\s-]*(?:month|week|quarter|year)(?:s|ly)?\b"
    r"|\bhalf[\s-]year(?:ly)?\b|\b(?:ended|ending|cumulative(?:ly)?|ytd|ttm|ltm)\b"
    r"|\bto[\s-]date\b"
    # Before a day, of which `split_days` leaves only the space.
    r"|\b(?:from|to|through|until|till|since|by|end\s+of)(?:\s+the)?\s{4,}"
    r"|\b(?:3|6|9|12)M\s{4,}|\s{4,}/\s?\d{2}\b", re.IGNORECASE)


def _for_how_long_is_unclear(texts: Iterable[str]) -> bool:
    """Whether the first of the texts that names a day, or one before it, leaves
    open how long the time was that ended then."""
    for text in texts:
        days, rest = split_days(text)
        # "Yesterday" is a day long.
        if _LENGTH_OF_TIME.search(rest) or any(
                re.fullmatch(r"\d{4}-\d\d-\d\d", day) and re.search(r"\d", written)
                for _, written, day in days_written(text)):
            return True
        if days:
            break
    return False


def figure_meant(texts: list[str], question: str = "") -> Optional[Figure]:
    """Which figure is meant, from the first of the texts that says so, and
    last from the question. None unless it is clear.

    The last text is the whole one, the others are what is said of the figure.
    """
    about = _first_said(topics_in(text) for text in [*texts, question])
    subject = _first_said(subjects_in(text, loose=loose) for text, loose in [
        *((text, False) for text in texts), (question, True)])
    day = _first_said(days_in(text) for text in [*texts, question])
    if not about or not subject or day in (None, VAGUE):
        return None
    if any(_is_forecast(text, day, question) for text in texts[:-1]):
        return None
    if about[0] in _ADDS_UP and _for_how_long_is_unclear([*texts, question]):
        return None
    asked = next((found for text in _SENTENCE_END.split(question)
                  if topics_in(text) and (found := forms_of(subject, text))), set())
    forms, is_next_to_it = _first_forms(subject, texts[:-1])
    elsewhere: set[str] = set()
    if not forms:
        # "Porsche was €65. Porsche SE is a holding." does not say whose price
        # it is, unless one was asked for.
        forms = asked
        elsewhere = set().union(*(forms_of(subject, text) for text in [*texts, question]))
    # "It was €65, according to Porsche SE", when the price of Porsche AG was asked for.
    if not is_one_company(forms | elsewhere | (set() if is_next_to_it else asked)):
        return None
    # Said without a day, it is about the day it is said.
    return Figure(*about, subject, day or today().isoformat(), full_form(forms),
                  "" if forms else full_form(elsewhere))


def _first_forms(subject: str, texts: Iterable[str]) -> tuple[set[str], bool]:
    """The forms of the company in the first of the texts that has one, and whether
    they stand next to the figure. When only the name does, "the share price of
    Porsche was €65, according to Porsche SE", the others in that text say nothing."""
    for text in texts:
        next_to_it = _forms_next_to_the_figure(subject, text)
        if found := set(next_to_it) - {""} or (set() if next_to_it else forms_of(subject, text)):
            return found, bool(next_to_it)
    return set(), False


_FORM_IN_BRACKETS = re.compile(rf"\(\s*({'|'.join(_FORMS)})\s*\)", re.IGNORECASE)
_NAME_ENDS = re.compile(r"[.,;:!?\n\d]|\b(?:is|was|are|were|has|had|at|on|in|per|via|by|from|according)\b")


def _forms_next_to_the_figure(subject: str, text: str) -> list[str]:
    """The form of the company wherever a figure of it is named, and both in "the
    share price of Porsche AG and Porsche SE"."""
    found = []
    for _, _, before, after in _mentions(_FORM_IN_BRACKETS.sub(r" \1 ", text)):
        if _name(before, after, False) != subject:
            continue
        follows = _NAME_FOLLOWS.match(after)
        if follows and (forms := _forms_in_order(
                subject, _NAME_ENDS.split(after[follows.end():])[0])):
            found += forms if forms[0] else [""]
        elif forms := _forms_in_order(subject, re.split(r"[.,;:!?\n]", before)[-1]):
            found += forms if forms[-1] else [""]
    return found


# "Fell by €0.03", "about €0.60", "€0.03 lower", "between €0.50 and €0.70",
# "€0.60 or €0.70", "€0.60?", ">€0.60", "€0.60+", "€0.60 at most".
_INEXACT_BEFORE = re.compile(
    r"(?:\b(?:by|up|down|than|from|between|least|most|about|around|roughly"
    r"|approximately|nearly|almost|over|under|above|below|rose|fell|gained"
    r"|lost|added|dropped|shed)\s+|[~<>≤≥≈±]=?\s*)$", re.IGNORECASE)
_INEXACT_AFTER = re.compile(
    rf"\s*(?:(?:{SCALE}|[kmb])\b\s*)?"
    r"(?:(?:more|less|cheaper|higher|lower|extra|too|off|above|below|over|under"
    rf")\b|per\s+(?!share)|(?:to|-|–|/)\s*(?:[€$£¥\d]|(?:{CODES})\b)"
    rf"|and\s+(?:[€$£¥]|(?:{CODES})\b)"
    # Spaces only after a comma: those before it are taken above, and twice in
    # a row would take minutes on a long gap.
    r"|(?:[,.;]\s*)?or\b|\?|\+|-ish\b"
    r"|(?:,\s*)?(?:plus|min(?:imum)?|max(?:imum)?|approx(?:imately)?|roughly"
    r"|give\s+or\s+take|at\s+(?:least|most))\b)", re.IGNORECASE)


def is_exact_value(text: str, span: tuple[int, int]) -> bool:
    """Whether the amount is given as the figure's value, and not as a
    change, a comparison or an estimate."""
    return not (_INEXACT_BEFORE.search(text[:span[0]])
                or _INEXACT_AFTER.match(text, span[1]))


# "Not €0.65", "is no longer at €0.65", "the €0.65 I gave was wrong", "€0.65
# is not what it cost", "€0.65, that is not right".
_WRONG = (r"(?:(?:simply|just|clearly|completely|obviously)\s+)?"
          r"(?:wrong|incorrect|false|outdated|mistaken)|not\s+(?:right|correct|true"
          r"|it|(?:the|its)\s+(?:\w+\s+){0,2}?(?:price|value|figure|number|amount|one))")
_CALLED_WRONG_BEFORE = re.compile(
    r"(?:\b(?:not|never|cannot|no\s+longer|instead\s+of|rather\s+than)|n['’]t)\s+"
    r"(?:(?:be|been|at|the|worth|trading|now|currently|actually)\s+){0,3}$",
    re.IGNORECASE)
_CALLED_WRONG_AFTER = re.compile(
    r"(?:\s+(?!(?:and|but|while|so)\b)[\w’'-]+){0,5}?\s+(?:is|was)(?:"
    rf"\s+(?:{_WRONG}|not|never)|n['’]t)\b"
    r"|[^.!?\n]*?[\s,;–—-](?:that|this|which|it)(?:['’]s|\s+(?:is|was))"
    rf"\s+(?:{_WRONG})\b",
    re.IGNORECASE)


def is_called_wrong(text: str, span: tuple[int, int]) -> bool:
    """Whether the text says that the amount is not the value."""
    return bool(_CALLED_WRONG_BEFORE.search(text[:span[0]])
                or _CALLED_WRONG_AFTER.match(text, span[1]))


_LOSS = re.compile(r"\b(?:loss(?:es)?|lost|losing|negative|deficit|minus|in\s+the\s+red)\b",
                   re.IGNORECASE)


def may_be_a_loss(figure: Figure, amount: str, texts: Iterable[str]) -> bool:
    """Whether an amount without a minus is perhaps meant to have one: "a €10
    million loss", "negative at €10 million", "(€10 million)"."""
    if figure.topic != "company_financials" or "revenue" in figure.measure:
        return False
    return not is_negative(amount) and any(
        _LOSS.search(text) or any(
            is_negative(said[0])
            or (text[:said.start()].endswith("(") and text.startswith(")", said.end()))
            for said in amounts_in(text))
        for text in texts)


# "€0.30 adjusted for the split", "€5 million (net)", "€0.30 on average", but not
# "€0.30, with average volume", "after tax changes" or "above the average".
_AVERAGE = (r"(?:^|[^\w\s]\s*|\d\s+|\b(?:on|as|at|in|is|was|are|were|being|using|and|or|but"
            r"|while|when|where|once|if|with|though|although|because|since|also|only|just|it|them"
            r"|(?:show|give|use|mean|represent|reflect|quote|cite|take)s?|refers?\s+to|here"
            r"|\w+ed|(?:now|still|always|already|\w+ly)(?=\s+(?:(?:an?|the)\s|averages\b)))\s+)"
            r"(?:(?:an?|the|its|their|this|that|these|those)\s+)?(?:(?:(?:volume-)?weighted|simple|moving|rolling"
            r"|daily|weekly|monthly|quarterly|yearly|annual|closing|\d+-(?:day|week|month))\s+)*"
            r"averages?")
_FIGURE_NOUN = (r"(?:(?:figure|price|value|one|quote|result|profit|revenue)s?|loss(?:es)?|earnings|ebitda"
                r"|data|numbers)")
_NO_NOUN = (r"(?:for|on|of|in|at|by|as|per|to|from|during|over|since|after|before|until"
            r"|and|or|but|while|when|with)")
_HOW_OFTEN = r"(?:dai|week|month|quarter|year)ly"
_NOT_OF_A_NOUN = (
    rf"\b(?!\s+(?!(?:{_NO_NOUN}|basis|terms"
    rf"|(?:(?!(?:and|or|but)\b)[\w’'-]+\s+){{0,2}}(?:{_FIGURE_NOUN}|clos(?:e|ing))"
    r"|it|this|them|these|those|the\s+(?:price|figure|value)s?"
    # "Adjusted daily", "adjusted daily for splits", but not "adjusted daily volume"
    rf"|(?:up|down)(?:wards?)?|{_HOW_OFTEN}(?!\s+(?!{_NO_NOUN}\b)\w)|(?!{_HOW_OFTEN}\b)\w+ly"
    # "Adjusted today", "adjusted twice", "adjusted because of the split"
    r"|today|tonight|yesterday|tomorrow|now|then|last|next|earlier|later|ago|already|again|too|also"
    r"|so|here|there|once|twice|each|every|always|throughout|through|under|using|via|within|without"
    r"|because|due|given|following|where|whereas|if|unless|although|though|than|like|except|instead"
    r"|rather|\d+\s+times|\d+:\d+|\d+[\s-]for[\s-]\d+)\b)\w)")
_SAID_ALONE = (r"\b(?:[^\W\d_]+-){0,3}(?:(?:un)?adjusted|(?:pre|post|before|after)-tax"
               r"|(?:before|after)\s+(?:tax|interest)|net|gross|medians?|intraday"
               r"|pre-market|after-hours|(?:un)?diluted|normali[sz]ed|weighted(?!\s+average)")
_KIND_SAID_LATER = re.compile(_SAID_ALONE + ")" + _NOT_OF_A_NOUN, re.IGNORECASE)
_AVERAGE_SAID_LATER = re.compile(_AVERAGE + _NOT_OF_A_NOUN, re.IGNORECASE)
# These say what a figure is only next to it, with an article or on their own: "the
# price is expected to rise" and "the lowest price of the year" are said of a plain one.
_OTHER_KINDS = (r"(?:[^\W\d_]+-){0,3}(?:minimum|maximum|weighted|underlying|comparable|attributable|opening"
                rf"|target|estimated?|expected|forecast|consensus|guidance|outlook|{_LESS_COMMON})")
# "Excluding one-offs", "before exceptional items", "from continuing operations".
_ITEMS = (r"[\s-]+(?:[\w-]+\s+){0,2}?(?:one[\s-]?(?:off|time)|items?|exceptionals?|specials?|minorit(?:y|ies)"
          r"|goodwill|depreciation|amorti[sz]ation|impairments?|write-?(?:off|down)s?|dividends?)")
_LEFT_OUT = (rf"\b(?:excluding|excl|stripping\s+out|(?:before|after|without|net\s+of|ex){_ITEMS}"
             r"|from\s+(?:dis)?continu(?:ing|ed)\s+(?:operations|business))")
_CALLED_THAT = re.compile(
    rf"(?:^|[,;:([–—*]|\s-)\s*(?:(?:an?|the|its)\s+)?(?P<alone>{_OTHER_KINDS})"
    r"(?:\s+(?:closing|share|stock|price|figure|value|one))*\s*"
    r"(?:$|[^\w\s]|(?:on|in|for)\s+(?:[QH]?\d|[^\W\d_]+\s\d))"
    rf"|\b(?:is|was|are|were)\s+(?P<is>{_OTHER_KINDS})\s*(?:$|[^\w\s])"
    rf"|\b(?:on|in)\s+(?:(?:an?|the|its)\s+)?(?P<basis>{_OTHER_KINDS})\s+(?:basis|terms)\b"
    r"|\bat\s+(?:the\s+)?(?P<at>open(?:ing)?)\b(?!\s+of\s+(?!trad))"
    r"|\(\s*(?P<peak>highest|lowest|high|low)\s*\)"
    rf"|(?P<without>{_LEFT_OUT})"
    r"|\b(?:this|that|it|these|those|which|here|prices?|figures?|values?|one|amount)\s+"
    r"(?:is|was|are|were|shows?|gives?|means?|represents?|reflects?|refers?\s+to)\s+"
    r"(?:(?:only|just|merely|really|actually)\s+)?(?:an?|the|its|their)\s+"
    rf"(?:[\w’'-]+\s+){{0,2}}?(?P<named>{_OTHER_KINDS})\b", re.IGNORECASE)
_A_KIND = re.compile(_SAID_ALONE + r"|averages?)\b", re.IGNORECASE)
_NOT_THAT_KIND = re.compile(    # but "not only adjusted", "not fully adjusted"
    r"(?:\b(?:not|never|neither|nor|no\s+longer|no|without|cannot)|n['’]t)\s+"
    r"(?:(?:have|has|find|found|know|given?|shown?|included?|used?|provided?|quoted?|report(?:ed)?"
    r"|mean|represent|reflect|refer\s+to|be)\s+)?"
    r"(?:(?:an?|the|its|on|in|been|being|yet|even|really|actually|currently|any)\s+){0,3}"
    + _A_KIND.pattern, re.IGNORECASE)
# "The split-adjusted price is not available": the one that was given is another.
_IS_NOT_GIVEN = re.compile(
    r"(?:(?:\b(?:not|never|no\s+longer|cannot)|n['’]t)\s+"
    r"(?:(?:be|been|yet|currently|publicly|easily|always|to\s+be)\s+){0,2}"
    r"(?:available|known|given|shown|included|reported|stated|used|found|meant|here|calculated"
    r"|published|provided|listed|quoted|disclosed|determined|exist|what|this|that|the\s+(?:one|same))"
    r"|\b(?:unavailable|unknown|missing|unclear|pending|unpublished|undisclosed|differ(?:s|ed|ent)?"
    r"|separate|elsewhere|another|(?:higher|lower)(?!\s+than\s+(?!this|that|it\b))))\b", re.IGNORECASE)
_THE_ONE_GIVEN = re.compile(
    r"\b(?:this|that|these|those|which|it|such)\b(?!\s+(?:year|half|quarter|month|week|day|time)s?\b)",
    re.IGNORECASE)
# "The gross profit is shown", "we use the gross profit", "this gross profit".
_IS_THE_ONE_GIVEN = re.compile(
    _THE_ONE_GIVEN.pattern + r"|\b(?:use[sd]?|using|show(?:s|n|ed)?|give[ns]?|gave|quote[sd]?|mean(?:s|t)?"
    r"|cite[sd]?|list(?:s|ed)?|state[sd]?|report(?:s|ed)?|refer(?:s|red)?|represent(?:s|ed)?"
    r"|reflect(?:s|ed)?|take[ns]?|took|here|above|below|round(?:ed)?)\b", re.IGNORECASE)
_CLAUSE_BEGINS = re.compile(     # not in "April 14, 2022"
    r"(,(?!\s*\d{4}\b)|[;()]|\s[–—-]\s|\b(?:while|whereas|and|but|or|although|though|because|since|when|where|with|as|if|once"
    rf"|until|which|that|(?:after|before)(?!\s+(?:tax|interest)\b|{_ITEMS}))\b)", re.IGNORECASE)
_ITS_VERB = re.compile(
    r"((?:[^\s,;]+\s+){0,8}?)(?:is|was|are|were|be|been|being|has|had|have|will|would|can|could"
    r"|may(?!\s+\d)|might|must|should|do|does|did|rose|fell|grew|went|came|stayed|remained|increased|decreased"
    r"|declined|dropped|gained|jumped|climbed)\b", re.IGNORECASE)
# Before what a clause speaks of.
_FIRST_WORDS = re.compile(
    r"(?:(?:also|only|just|all|both|then|thus|so|(?!(?:19|20)\d\d\b)\d+)(?![\w%-])[\s:()–—-]*)*", re.IGNORECASE)
_WHAT_WAS_LAST_NAMED = re.compile(
    r"\b(?:it|this|these|those|they|one|ones)\b", re.IGNORECASE)
_THE_FIGURE = re.compile(
    r"\b(?:i|we|you|he|she|everything|here|there"
    # "The average is", "the average used", but not "the average volume is".
    r"|averages?(?:(?=\s+(?:is|was|are|were|has|have|had|will|would|can|could|may|might|must|should|does|did"
    rf"|do|\w+ed|shown|given|taken|that|which|we|i|you|they)\b)|{_NOT_OF_A_NOUN})"
    r"|(?<!target )prices?(?!\s+(?:targets?|forecasts?|estimates?|guidance|changes?|range)\b)"
    r"|figures?|values?|amounts?|(?:the|all)\s+numbers(?!\s+of\b)|data|quot(?:es?|ations?)"
    # Never read in two ways, or a long row of such words takes forever.
    rf"|^(?>(?:(?:the|all|these|those|its|their|our|both|final|{_SAID_ALONE}|average)|\w+ed)\s+)*)"
    r"numbers(?!\s+of\b)"
    r"|clos(?:e|ing)|levels?|results?|series|shares?|stock|splits?|dividends?|basis"
    r"|adjustments?)\b", re.IGNORECASE)
_BEGINS_WITH_NO_NOUN = re.compile(
    r"(?:in|at|for|by|from|per|on|of|to|net|gross|pre-tax|before|after|[\w-]+ed|\d\S*"
    r"|excluding|excl|stripping|without|ex|medians?|intraday|pre-market|after-hours|\S*weighted"
    rf"|{_OTHER_KINDS}(?=\s*$))\b", re.IGNORECASE)
_CHANGED_IT = re.compile(
    r"\badjusted\s+(?:it|this|that|these|those|them|(?:\w+\s+){0,2}(?:price|figure|value)s?)\b",
    re.IGNORECASE)


# "The share price of Tallink for May 2, 2023", "the May 2, 2023 price", but not
# "the price was adjusted on May 2, 2023" or "in 2023 prices were adjusted".
_A_FIGURE = (r"(?:prices?|figures?|values?|numbers|data|ones?|that|those|quot(?:es?|ations?)|results?"
             r"|shares?|stock|profits?|loss(?:es)?|income|earnings|revenues?|sales|turnover|ebitda"
             r"|capitali[sz]ation|cap)")
_A_FIGURE_OF = re.compile(
    rf"\b{_A_FIGURE}(?:\s+(?:of|for)\s+[^,;()]{{1,40}}?)?\s+(?P<how>for|of|on|at|in)\s+(?:the\s+)?$",
    re.IGNORECASE)
# What can say for certain which day is meant, unlike "last week".
_A_CERTAIN_DAY = re.compile(
    r"(?:19|20)\d\d|\b(?:today|tonight|yesterday|tomorrow|this\s+(?:morning|afternoon|evening)"
    r"|current|latest|most\s+recent)\b", re.IGNORECASE)
# "Today the price is adjusted" does not say that it is today's price.
_SAYS_WHEN = re.compile(
    r"(?:to(?:day|night|morrow)|yesterday|this|currently|(?:right\s+)?now|at|as)\b(?!['’]s)", re.IGNORECASE)
_BEFORE_ITS_DAY = re.compile(r"(?:^|\b(?:the|its|their|our|for)\s|['’]s\s)\s*$", re.IGNORECASE)
_THEN_A_FIGURE = re.compile(
    rf"(?:['’]s)?\s+(?:(?:the|its|their|our)\s+)?(?:[\w’'-]+\s+){{0,3}}?{_A_FIGURE}\b", re.IGNORECASE)
_JUST_A_TIME = re.compile(
    r"\s*(?:(?:for|of|on|at|in|from|until|to)\b\s*)?(?:(?:the|all|any|every)\b\s*)?"
    r"(?:(?:earlier|later|before|after|onwards?|older|newer|previous|prior|following)\b\s*)?"
    r"(?:(?:day|date|quarter|period|year|month)s?\b\s*)?", re.IGNORECASE)
# "Prices before May 2, 2023", "the price for May 2, 2023 is adjusted too".
_OF_MORE_DAYS_BEFORE = re.compile(
    r"\b(?:before|after|since|until|till|through|from|to|between|by|than|starting|beginning|ending"
    r"|as\s+of)\s+(?:the\s+)?$", re.IGNORECASE)
_OF_MORE_DAYS_AFTER = re.compile(
    r"\s*,?\s*(?:(?:and|or)\s+)?(?:(?:all|any|every)\s+)?(?:(?:onwards?|on(?!\s+average)|earlier|later"
    r"|older|newer|before|after|since|until|till|through|to|back|forward|beyond|previous|prior|following)\b"
    r"|[–—-]\s*(?=\d|[a-z]{3,9}\.?\s+\d))", re.IGNORECASE)
_NOT_ONLY_THEN = re.compile(
    r"\b(?:including|also|too|as\s+well|even|likewise|same|both|all|every|each|again|like)\b",
    re.IGNORECASE)


# "Nordea's figures", "Nordea share prices": whose they are, without a topic word.
_FIGURES = re.compile(
    r"\b(?:(?:share|stock)\s+)?(?:prices|price|figures?|numbers|values?|results?|data|quotes?|shares)\b",
    re.IGNORECASE)
# "According to Nordea's data" says where the figure is from.
_AS_A_SOURCE = re.compile(
    r"\b(?:according\s+to|from|per|by|via|based\s+on|using|citing|sources?:?|in|with|on|at)\s+"
    r"(?:[^\s,;:()]+\s+){0,4}$", re.IGNORECASE)
# At the start of a sentence these are no company: "Quoted prices are adjusted".
_NO_COMPANY = re.compile(
    r"(?:\w+(?:ed|ly)|all|here|note|both|such|most|many|some|any|several|other|earlier|previous|prior|past|older"
    r"|recent|market|above|below|following|nominal|raw|official|public|different|similar|these|those"
    r"|\w+ing)", re.IGNORECASE)
_ADJUSTED_FOR = re.compile(r"\b(?:adjusted\s+for|net\s+of)\s+(?:the\s+)?[\w-]+", re.IGNORECASE)


def _says_which_day(figure: Figure, clause: str, is_told: bool) -> Optional[bool]:
    """Whether a clause speaks of a figure of the same day, or of another one:
    "the share price for May 2, 2023". None when it does not say."""
    days = days_written(clause) if _A_CERTAIN_DAY.search(clause) else []
    if not days:
        return None
    if not all(_is_another_day(day, figure.day) for _, _, day in days):
        return True         # or perhaps the same: "for last week"
    start, written, _ = days[0]
    before, after = clause[:start], clause[start + len(written):]
    if _is_just_a_time(clause):
        return False
    of_it = _A_FIGURE_OF.search(before)
    # "We adjusted the price on May 2, 2023" says when that was done.
    is_of_it = (of_it and (is_told or of_it["how"].lower() in ("for", "of"))
                or _BEFORE_ITS_DAY.search(before) and _THEN_A_FIGURE.match(after)
                and not _SAYS_WHEN.match(clause, start))
    return False if is_of_it else None


def _is_just_a_time(clause: str) -> bool:
    """Whether a clause is no more than "for May 2, 2023" or "earlier"."""
    return bool(_JUST_A_TIME.fullmatch(split_days(clause)[1]))


def _with_days_in_one_piece(text: str) -> str:
    """The text with "May 2, 2023" as "May 2  2023", so that no clause ends there."""
    pieces, end = [], 0
    for start, written, _ in days_written(text):
        pieces += [text[end:start], written.replace(",", " ")]
        end = start + len(written)
    return "".join(pieces) + text[end:]


_QUARTERS = {"q1": {1}, "q2": {2}, "q3": {3}, "q4": {4}, "h1": {1, 2}, "h2": {3, 4}}


def _is_another_day(day: str, other: str) -> bool:
    """Whether two days, or longer times, have nothing in common for sure."""
    if not (day and other) or day[0] in (VAGUE, ABOUT) or other[0] in (VAGUE, ABOUT):
        return False
    if day[:4] != other[:4]:
        return True
    part, other_part = _QUARTERS.get(day[5:]), _QUARTERS.get(other[5:])
    if part and other_part:
        return not part & other_part
    if day[5:6] in ("q", "h") or other[5:6] in ("q", "h"):
        return False        # a business year can begin in any month
    shared = min(len(day), len(other))
    return day[:shared] != other[:shared]


def _is_of_more_days(text: str) -> bool:
    """Whether a text speaks of a longer time than the days that it names:
    "prices until May 2, 2023", or says something of them "too"."""
    return bool(_NOT_ONLY_THEN.search(text)) or any(
        _OF_MORE_DAYS_BEFORE.search(text[max(0, start - 40):start])
        or _OF_MORE_DAYS_AFTER.match(text, start + len(written))
        for start, written, _ in days_written(text))


@lru_cache(maxsize=4096)
def _names_the_figure(figure: Figure, form: str, text: str) -> Optional[bool]:
    """Whether a text names this figure or a kind of it, "the adjusted share
    price", or another one, "the share price of Nordea". None when it names no
    figure. The form is there because figures that differ only in it are equal."""
    text = _ADJUSTED_FOR.sub(" ", text)     # "for inflation", "for earnings"
    named = [is_kind_of(figure, topic, measure)
             and _whose(before, after, figure.subject) in ("", figure.subject)
             for topic, measure, before, after in _mentions(text)
             ] or [whose == figure.subject for whose in _whose_figures(text, figure.subject)]
    if not named:
        return None
    forms = forms_of(figure.subject, text)
    return any(named) and (
        not forms or any(same_company(form, other) for other in forms))


def _whose_figures(text: str, known: str = "") -> set[str]:
    """The companies of "Nordea's figures" and "the prices of Nordea"."""
    return {_whose(before, _just_after(text, figures.end()), known)
            for figures in _FIGURES.finditer(text)
            if not _AS_A_SOURCE.search(before := _just_before(text, figures.start()))} - {""}


def _whose(before: str, after: str, known: str) -> str:
    """The company named next to a figure. "Quoted" and the like, with which a
    sentence begins, is none, unless it is part of the ``known`` "United Airlines"."""
    if known and _name(before, after, False) == known:
        return known
    clause = re.split(r"[.,;:!?()\n]", before)[-1]
    first = _WORD.search(clause)
    if first and _NO_COMPANY.fullmatch(first[0]):
        before = clause[first.end():]
    return _name(before, after, False)


def is_kind_of(figure: Figure, topic: str, measure: str) -> bool:
    """Whether it is that figure or a kind of it, such as an adjusted price."""
    return topic == figure.topic and (
        topic == "share_price" or not _which(measure).isdisjoint(_which(figure.measure)))


def _kinds(measure: str) -> set[str]:
    """What kind of a figure it is: "net" for "net_profit"."""
    return {word for word in measure.split("_") if _IS_QUALIFIER.fullmatch(word)}


def _which(measure: str) -> set[str]:
    """Which figure it is: "profit" for "net_profit_per_share"."""
    words = {"earnings" if word == "eps" else word for word in measure.split("_")}
    return {word for word in words - _kinds(measure) if not _SAYS_MORE.fullmatch(word)}


# "Growth", "margin", "per share": two figures that have only these in common differ.
_SAYS_MORE = re.compile(
    r"per|share|before|after|tax|interest|(?:target|forecast|estimate|guidance|outlook|expectation"
    r"|change|increase|decrease|rise|fall|gain|drop|growth|range|average|high|low|record|margin)s?"
    r"|(?:un)?adjusted")


def _said_of_the_figure(figure: Figure, text: str, *, after_amount: bool) -> str:
    """What a text says of a figure, without the clauses about something else:
    "while volume was adjusted for the season", "and volume was high on average".
    It is what follows the amount in its sentence, or another sentence."""
    tells_days = bool(_A_CERTAIN_DAY.search(text))
    if tells_days:
        text = _with_days_in_one_piece(text)
        tells_days = not _is_of_more_days(text)
    first, *rest = _CLAUSE_BEGINS.split(text)
    kept, of_it = [], True
    last_named = True       # "it" is the figure until another one is named
    in_a_list = None        # "the prices for May 2, 2023 and April 14, 2022"
    for_that_day = False    # "for May 2, 2023, the price is adjusted"
    for begins_with, clause in [("", first), *zip(rest[::2], rest[1::2])]:
        told = clause.strip()
        if not (figure.subject and told.lower().startswith(figure.subject.replace("_", " "))):
            told = told[_FIRST_WORDS.match(told).end():]        # not of "All Nippon Airways"
        if not told:
            continue
        verb = _ITS_VERB.match(told)
        about = verb[1] if verb else told
        if not verb and set(about.lower().split()) - _COMPANY_WORDS == set(figure.subject.split("_")):
            continue            # "Tallink (adjusted for splits) share price"
        names_it = _names_the_figure(figure, figure.form, about)
        if names_it and begins_with and _is_of_another_kind(figure, about) and amounts_in(told):
            names_it = False        # "and the adjusted share price was €0.60"
        if names_it and (begins_with or not after_amount) and (
                _is_called_another(figure, about) and not _IS_THE_ONE_GIVEN.search(told)):
            names_it = False        # "gross profit grew rapidly", of a net profit
        of_its_day = _says_which_day(figure, about, bool(verb)) if tells_days else None
        if names_it is None and _is_just_a_time(about):
            if in_a_list is None and not verb:
                for_that_day = of_its_day is False and told[:4].lower() == "for "
                continue
            names_it = of_its_day or in_a_list
        elif of_its_day is False or for_that_day and of_its_day is None:
            names_it = False
        for_that_day = False
        if names_it is not None:
            last_named = names_it
        follows_amount = after_amount and not begins_with
        absent = None if follows_amount else _IS_NOT_GIVEN.search(told)
        if absent and _is_of_another_kind(figure, whose := told[:absent.start()]
                                          ) and not _THE_ONE_GIVEN.search(whose):
            names_it, last_named = False, True      # "so this is the unadjusted one"
        if follows_amount and names_it is False:
            told = _before_the_next_figure(told)
            of_it = is_kept = True
        elif names_it is False:
            of_it = is_kept = False
        elif after_amount and begins_with.strip() in ",;()–—-" and (follows_amount or not verb):
            of_it = is_kept = True      # ", adjusted for the split"
        elif names_it:
            of_it = is_kept = True
        elif not about or not verb and _BEGINS_WITH_NO_NOUN.match(told):
            is_kept = of_it and last_named      # "and was adjusted": the same as before
        else:
            is_kept = bool(_THE_FIGURE.search(about)
                           or last_named and _WHAT_WAS_LAST_NAMED.search(about))
            of_it = is_kept if verb or not after_amount else of_it
        in_a_list = None if verb else is_kept
        if is_kept or names_it is not False and _CHANGED_IT.search(told):
            kept += [begins_with, told]
    return " ".join(kept).strip()


def _before_the_next_figure(text: str) -> str:
    """The text up to "average share price of Nordea"."""
    words = text[:min((found.start() for pattern in (*(hint for hint, _ in _TOPIC_HINTS), _FIGURES)
                       if (found := pattern.search(text))), default=None)].split()
    while words and _IS_QUALIFIER.fullmatch(words[-1].lower()):
        words.pop()
    return " ".join(words)


_MOVED_ON_AVERAGE = re.compile(
    r"\b(?:up|down|r[io]s(?:e|es|en|ing)|f[ae]ll(?:s|en|ing)?|gr[eo]w(?:s|n|ing)?|gain(?:s|ed|ing)"
    r"|los(?:t|es|ing)|declin(?:ed|es|ing)|dropp(?:ed|ing)|(?:in|de)creas(?:ed|es|ing)"
    r"|chang(?:ed|es|ing))(?:\s+(?:by\s+)?[€$£¥]?\d\S*)?\s+on\s+average\b", re.IGNORECASE)


def says_which_kind(message: str, answer: str) -> bool:
    """Whether a message names a kind of a figure, "net profit", where the answer
    has just "profit". What the answer already calls it makes nothing clearer."""
    in_message, in_answer = (
        {kind for _, measure in topics_in(text) for kind in _kinds(measure)}
        for text in (message, answer))
    return not in_message <= in_answer


def is_perhaps_another(figure: Figure, text: str, amount: re.Match) -> bool:
    """Whether the words before or after an amount make it another figure than
    ``figure``, "Tallink share price, adjusted for splits, was €0.65", or another
    sentence says so of all: "The prices are adjusted for splits."."""
    if is_per_share(text, amount.span()):
        figure = for_one_share(figure)
    if _WITH_A_CAPITAL.search(text):
        figure, text = _with_names_marked(figure, text)
    before = _SENTENCE_END.split(text[max(0, amount.start() - _AROUND):amount.start()])[-1]
    if amounts_in(before):      # what follows an earlier one can be about that
        before = before[max((named.end() for pattern, topic in _TOPIC_HINTS if topic == figure.topic
                             for named in pattern.finditer(before)), default=len(before)):]
    end = _SENTENCE_END.search(text, amount.end())
    end = end.start() if end else len(text)
    now = today()
    return _is_of_another_kind(figure, _said_of_the_figure(
        figure, before, after_amount=False)) or _is_of_another_kind(figure, _said_of_the_figure(
            figure, text[amount.end():end], after_amount=True)) or any(
            _is_said_of_another_kind(
                figure if names_one else replace(
                    figure, subject="", day=figure.day if names_a_day else "", form=""),
                figure.form if names_one else "", sentence, now)
            for sentence, names_one, names_a_day in _said_of_a_kind(text))


def _marked(word: re.Match) -> str:
    return ("x" if word[0].islower() else "X") + word[0][1:]


def _with_names_marked(figure: Figure, text: str) -> tuple[Figure, str]:
    """The figure and the text, with "Xedian Technologies" for "Median Technologies".
    So no word of a company's name is taken for a kind of figure. Every letter
    stays in its place."""
    whose = "_".join(re.sub(rf"\b{_LESS_COMMON}\b", _marked, word)
                     for word in figure.subject.split("_"))
    names = _names_like_kinds(text)
    if whose != figure.subject:
        names |= {figure.subject}
    return replace(figure, subject=whose), _mark_names(text, frozenset(names))


@lru_cache(maxsize=64)
def _names_like_kinds(text: str) -> frozenset[str]:
    return frozenset(name for name in subjects_in(text) if any(
        re.fullmatch(_LESS_COMMON, word) for word in name.split("_")))


@lru_cache(maxsize=64)
def _mark_names(text: str, names: frozenset[str]) -> str:
    if not names:
        return text
    longest_first = sorted(names, key=lambda name: (-len(name), name))
    return re.sub(
        r"\b(?!(?-i:[a-z]))(?:" + "|".join(
            r"[\W_]{1,3}".join(map(re.escape, name.split("_"))) for name in longest_first) + r")\b",
        lambda name: _WITH_A_CAPITAL.sub(_marked, name[0]), text, flags=re.IGNORECASE)


@lru_cache(maxsize=4096)
def _is_said_of_another_kind(figure: Figure, _form: str, sentence: str, _today: date) -> bool:
    """Whether another sentence says that the figure is, say, an adjusted one.
    The form is there because two figures that differ only in it are equal."""
    return _is_of_another_kind(
        figure, _said_of_the_figure(figure, sentence, after_amount=False))


def _is_of_another_kind(figure: Figure, text: str) -> bool:
    """Whether what a text says of a figure makes it another one: "adjusted"."""
    denied = [_A_KIND.search(kind[0])[0].lower() for kind in _NOT_THAT_KIND.finditer(text)]
    if any(_is_called(figure, kind) for kind in denied):
        return True
    text = _NOT_THAT_KIND.sub(" ", text)
    said = {kind[kind.lastgroup].lower() for kind in _CALLED_THAT.finditer(text)}
    said |= {"_".join(kind[0].lower().split()) for kind in _KIND_SAID_LATER.finditer(text)}
    # "Up 5% on average" does not make the price an average one.
    if _AVERAGE_SAID_LATER.search(_MOVED_ON_AVERAGE.sub("", text)):
        said.add("average")
    # "Which is the adjusted share price".
    said |= {kind for topic, measure, _, _ in _mentions(re.sub("[()]", ",", text))
             if topic == figure.topic
             for kind in _kinds(measure) if _A_KIND.fullmatch(kind)}
    return not all(_is_called(figure, kind) for kind in said)


def _is_called_another(figure: Figure, text: str) -> bool:
    """Whether a text names a figure of another kind than the one this figure is
    called by: "gross profit" or "net profit per share" for "net profit", but not
    "adjusted net profit"."""
    measures = [measure for topic, measure, _, _ in _mentions(text)
                if is_kind_of(figure, topic, measure)]
    a_share = measures_a_share(figure.measure)
    if measures and all(
            _COUNTS_ANOTHER.search(measure) and not _COUNTS_ANOTHER.search(figure.measure)
            or measures_a_share(measure) and not a_share
            or a_share and not measures_a_share(measure) and _IN_TOTAL.search(text)
            for measure in measures):
        return True
    said, own = {kind for measure in measures for kind in _kinds(measure)}, _kinds(figure.measure)
    if said & _WHICH_PROFIT and own & _WHICH_PROFIT:
        return not said & own & _WHICH_PROFIT       # both can be "record" or "adjusted"
    return bool(said and own) and not any(_is_called(figure, kind) for kind in said)


_WHICH_PROFIT = frozenset(("net", "gross", "operating"))


# "The price target", "the net profit margin": not a kind of that price or profit.
_COUNTS_ANOTHER = re.compile(
    r"(?:^|_)(?:target|forecast|estimate|guidance|outlook|expectation|change|increase|decrease"
    r"|rise|fall|gain|drop|growth|range|margin)s?(?:_|$)")
_IN_TOTAL = re.compile(r"\b(?:total|overall|whole)\b", re.IGNORECASE)


def _is_called(figure: Figure, kind: str) -> bool:
    """Whether a figure is of that kind by its name. "Adjusted" can repeat
    "split-adjusted"; "dividend-adjusted" can not."""
    kind = re.sub(r"(average|median)s$", r"\1", kind)
    if f"_{'_'.join(kind.split())}_" in f"_{figure.measure}_":
        return True
    *before, last = kind.split("-")
    return any(last == known[-1] and (not before or not known[:-1] or before == known[:-1])
               for known in (word.split("-") for word in _kinds(figure.measure)))


@lru_cache(maxsize=16)
def _said_of_a_kind(text: str) -> list[tuple[str, bool, bool]]:
    """The sentences that say what kind of a figure something is, and give no
    amount. And whether they name a figure or a company, and a day."""
    return [(sentence, bool(topics_in(sentence) or _whose_figures(sentence)), bool(days_written(sentence)))
            for sentence in _SENTENCE_END.split(text)
            if (_A_KIND.search(sentence) or _CALLED_THAT.search(sentence))
            and not amounts_in(sentence)]


def _sentence_at(text: str, position: int) -> str:
    start = 0
    for end in _SENTENCE_END.finditer(text):
        if end.start() >= position:
            return text[start:end.start()]
        start = end.end()
    return text[start:]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[^\W_a-z])|\n+")


def figures_of(text: str, question: str = "") -> list[tuple[re.Match, Optional[Figure]]]:
    """Every amount in a text, and the figure it is the value of.

    With one amount, the whole text and the question may say what it is. With
    several, each sentence has to say it for its own amount: otherwise one
    company's figure would be taken for another's.
    """
    amounts = amounts_in(text)
    sentences = [_sentence_at(text, amount.start()) for amount in amounts]
    figures = []
    for amount, sentence in zip(amounts, sentences):
        clear = (is_exact_value(text, amount.span())
                 and not is_called_wrong(text, amount.span())
                 and (len(amounts) == 1 or (
                     len(amounts_in(sentence)) == 1
                     and topics_in(sentence) and subjects_in(sentence)
                     and (days_in(sentence) or not days_in(text)))))
        figure = figure_meant([sentence, text], question) if clear else None
        if figure and _is_of_another(figure.subject, sentence, text):
            figure = None
        if figure and is_perhaps_another(figure, text, amount):
            figure = replace(figure, is_sure=False)
        if figure and is_per_share(text, amount.span()):
            figure = for_one_share(figure)
        if figure and may_be_a_loss(figure, amount[0], [sentence]):
            figure = None
        figures.append((amount, figure))
    return figures


def _nearby_window(text: str, span: tuple, radius: int = 80) -> str:
    s, e = span
    return text[max(0, s - radius): min(len(text), e + radius)]


def extract_claims(draft: str, question: str = "") -> list:
    """Return a list of FactualClaim found in the draft response.

    A draft with NO matches is presumed safe (chitchat, plan, etc.).
    A draft with low-stakes matches (e.g. a numeric value with no date
    or source) is also passed through — only HIGH-STAKES claims gate
    egress. Callers filter via FactualClaim.is_high_stakes().

    The `question` helps to tell what a figure is about when the draft
    does not say it.
    """
    if not draft:
        return []
    draft = without_marks(draft)
    out: list[FactualClaim] = []
    days = days_written(draft)

    # Currency / numeric matches anchor the claim
    for m, figure in figures_of(
            without_dots_in_names(draft), without_dots_in_names(without_marks(question or ""))):
        window = _nearby_window(draft, m.span(), radius=120)
        src_match = _SOURCE_PHRASE.search(window)
        attributed_source = ""
        if src_match:
            attributed_source = next(
                (g for g in src_match.groups() if g), ""
            ).strip()
        attributed_date = date_phrase(
            day for day in days if m.start() - 120 <= day[0] <= m.end() + 120)
        out.append(FactualClaim(
            text=m.group(0),
            kind=ClaimKind.NUMERIC_PRICE,
            span=m.span(),
            normalized_value=amount_at(m[0], (0, len(m[0]))),
            attributed_source=attributed_source,
            attributed_date=attributed_date,
            topic_hint=figure.topic if figure else _topic_hint_for(window),
            measure=figure.measure if figure else "",
            subject=figure.subject if figure else "",
            day=figure.day if figure else "",
            form=figure.form if figure else "",
            form_elsewhere=figure.form_elsewhere if figure else "",
            is_sure=not figure or figure.is_sure,
        ))

    return out


def has_high_stakes_claims(draft: str) -> bool:
    """Quick predicate: any claim in the draft requires backing?"""
    return any(c.is_high_stakes() for c in extract_claims(draft))
