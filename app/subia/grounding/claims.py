"""Factual-claim extractor (deterministic, hot-path-safe).

Identifies fragments in a draft response that REQUIRE backing evidence
before being sent to a user. The bar is intentionally narrow — we
only flag high-stakes claims (numeric + date OR numeric + source) so
chitchat and paraphrase aren't downgraded to ESCALATE.

What an amount is the value of is read from plain sentences only: one company,
one figure, one amount and at most one day, as in "Tallink's net profit was €10
million in Q3 2024." Every sentence of the text has to be one of these, or
clearly say nothing about figures. Otherwise the claim is not ``is_sure``, and
nothing is confirmed, refused or saved because of it. So a new wording needs no
new rule here: it is unclear until a shape below accepts it.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import combinations
from typing import NamedTuple, Optional

from .notation import SCALE, VAGUE, amount_at, amounts_in, days_in, days_written, today


class ClaimKind(str, Enum):
    NUMERIC_PRICE         = "numeric_price"          # currency amount
    NUMERIC_QUANTITY      = "numeric_quantity"       # bare large number with unit
    DATE_ATTRIBUTED_FACT  = "date_attributed_fact"   # "on April 14, 2022, X was Y"
    SOURCE_ATTRIBUTED     = "source_attributed"      # "(Source: X)" / "according to X"


@dataclass
class FactualClaim:
    text: str                    # the matched fragment (≤120 chars)
    kind: ClaimKind
    span: tuple                  # (start, end) in the draft
    normalized_value: str = ""   # e.g. "0.595" or "EUR 0.595"
    attributed_source: str = ""  # e.g. "Nasdaq Baltic" if mentioned
    attributed_date: str = ""    # e.g. "April 14, 2022" if mentioned
    topic_hint: str = ""         # heuristic — e.g. "share_price"
    measure: str = ""            # which figure of that topic, e.g. "net_profit"
    subject: str = ""            # whose figure, e.g. "tallink"; "" if unclear
    day: str = ""                # of which day, e.g. "2022-04-14"
    form: str = ""               # of the company, as written: "group"
    called: str = ""             # the company as written: "Tallink Grupp"
    is_sure: bool = True         # False when it may be another figure
    is_asked: bool = False       # True when it can well be another amount in an answer
    is_aside: bool = False       # True when its sentence may be of something else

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


# Map well-known source phrases to canonical URLs. Extend as encountered.
SOURCE_URLS = {
    "tallinn stock exchange": "https://nasdaqbaltic.com/",
    "nasdaq baltic":          "https://nasdaqbaltic.com/",
    "nasdaqbaltic":           "https://nasdaqbaltic.com/",
    "yahoo finance":          "https://finance.yahoo.com/",
    "google finance":         "https://www.google.com/finance/",
    "bloomberg":              "https://www.bloomberg.com/",
    "reuters":                "https://www.reuters.com/",
    "stockopedia":            "https://www.stockopedia.com/",
}


# ── Companies ────────────────────────────────────────────────────────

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


# ── Plain sentences ──────────────────────────────────────────────────
#
# The shapes are for a text that has "#" for every amount and "~" for every day.

_KIND = r"(?i:historical|current|closing|net|gross|operating|adjusted|average)"
_NO_OTHER_KIND = frozenset({"historical", "current", "closing"})
_WHAT = (r"(?i:(?:share|stock)\ price|market\ cap|valuation|revenue|earnings|EPS|profit"
         r"|EBITDA|GDP)")
# With these at its beginning, words with capitals are no name.
_NO_NAME = (r"(?:The|An?|It|Its|This|That|These|Those|Our|Your|My|His|Her|Their|We|You|They"
            r"|He|She|I|As|At|In|On|By|For|Of|To|From|With|Without|Unlike|And|Or|But|So|If"
            r"|When|While|After|Before|Since|Until|No|Not|Nope|Actually|However|Also|Then"
            r"|Now|Yes|What|Which|Who|How|Both|All|Each|Price|Figure|Value|Parent"
            r"|Subsidiary)")
_WORD = rf"\b(?!(?:{_KIND}|{_WHAT}|[QH]\d)\b)[^\W\d_a-z][\w&.’']{{0,30}}(?:-[^\W\d_a-z][\w&.’']{{0,30}})*"
# "Bank of America" and "Acme, Inc."
_AND_MORE = r"(?:\ (?:of\ (?:the\ )?|de\ |&\ )?|,\ (?=(?i:Inc|LLC|Ltd|Corp|Co|LP|PLC)\b))"
_NAME = rf"(?!{_NO_NAME}\b){_WORD}(?:{_AND_MORE}{_WORD}|\ (?:plc|ltd|inc|llc|gmbh)(?:['’]s)?\b){{0,4}}"
# Anybody types a question in small letters. "AS" is a company form.
_WORD_ASKED = rf"\b(?!(?:{_KIND}|{_WHAT}|(?!AS\b)(?i:{_NO_NAME}))(?![\w&]))[^\W\d_][\w&.’'-]{{0,30}}"
_NAME_ASKED = rf"{_WORD_ASKED}(?:{_AND_MORE}{_WORD_ASKED}){{0,4}}"

_DAY = r"(?:(?i:on|in|for|as\ of|at|during)\ )?(?:~|\(~\))"
_KNOWN_SOURCES = "|".join(
    re.escape(name) for name in sorted(
        [*SOURCE_URLS, "nasdaq", "morningstar", "marketwatch", "investing.com", "eurostat", "world bank"],
        key=len, reverse=True))
SOURCE = rf"(?:(?i:{_KNOWN_SOURCES})(?:['’]s)?(?i:\ (?:data|homepage|website))?|https?://[^\s()#~]+)"
SAID_BY = rf"(?:(?i:according\ to|via|per|from|source:)\ {SOURCE}|\((?i:source|via|per):?\ {SOURCE}\))"


def _figure_shape(name: str, aside: str = "") -> str:
    return (rf"(?P<the>(?i:the)\ )?(?:~(?:['’]s)?\ )?(?P<kind>(?:{_KIND}\ ){{0,4}})(?:(?P<name>{name})\ {aside})?"
            rf"(?:~\ )?(?P<kind_after>(?:{_KIND}\ ){{0,4}})(?P<what>{_WHAT})(?P<each>(?i:\ per\ share))?"
            rf"(?:\ (?i:of|for)\ (?i:the\ )?(?P<whose>{name}))?")


FIGURE = _figure_shape(_NAME)
# "It was €0.65": the figure is the one that was asked about.
_NOT_NAMED = (r"(?i:it|this|that|(?:the\ )?(?:(?:correct|actual|right|real)\ )?"
              r"(?:price|figure|value|number|amount))")
SUBJECT = rf"(?:{FIGURE}|{_NOT_NAMED}|(?P<only>{_NAME}))(?:,?\ {_DAY},?)?"
IS = (r"(?:(?P<now>\ (?i:is|are|stands\ at)|(?:(?<=\b[Ii]t)|(?<=\b[Tt]hat))['’]s)"
      r"|\ (?i:was|were|stood\ at|closed\ at|amounted\ to|came\ to)|:)(?:\ ~)?")
AMOUNT = r"\#(?P<per_share>(?i:\ per\ share))?"

_STATEMENT = re.compile(
    rf"(?:[-–•]\ )?(?:{SAID_BY},\ )?(?:{_DAY},?\ )?(?:{SUBJECT}{IS}\ )?{AMOUNT}"
    rf"(?:,?\ {_DAY})?(?:,?\ {SAID_BY})?(?:,?\ {_DAY})?[.!]?", re.VERBOSE)
_QUESTION = re.compile(
    rf"(?i:what|how\ much)(?:(?P<now>['’]s|\ (?i:is|are))|\ (?i:was|were))\ "
    rf"{_figure_shape(_NAME_ASKED)}(?:,?\ {_DAY})?\ ?\??", re.VERBOSE)
_NAMED_FIGURE = re.compile(rf"{FIGURE}(?:,?\ {_DAY})?", re.VERBOSE)
# For a sentence that is not plain: "Tallink (TAL1T) share price".
_ASIDE = r"(?:\([^()#~]{1,40}\)(?:['’]s)?\ )?"
_FIGURE_INSIDE = re.compile(rf"(?<!\w){_figure_shape(_NAME, _ASIDE)}(?!\w|\ target\b)", re.VERBOSE)
# "It is #", "trades at #", "a price of #": what it is said to be. Not in
# "it is below #", "it rose #", "it is no longer #" and "the # I gave was wrong".
_GIVEN_AS_IT = re.compile(
    rf"""(?:^|[,;:=(→–—-]\ ?|(?:\b(?:is|are|was|were|worth|at|of|to|(?:shares?|stock)\ costs?|found|sees?|gets?|you\ (?:\w+\ )?pay|says|shows|{_WHAT})|['’]s|~)\ )
    (?:(?:exactly|only|just|still|~)\ ){{0,2}}$""", re.IGNORECASE | re.VERBOSE)
# "It remains #", "the share price equals #": nearly all that can stand between.
_SAID_OF_IT = re.compile(
    r"""(?:\ [^\#]*\band(?=\ (?:now|still|remains?|stays?|equals?|costs?)\b))?
        (?:\ (?!(?:below|above|under|over|beneath|than|least|most|between|by(?!\ now)|from|up|down|about|around
              |approximately|roughly|nearly|almost|not|never|no(?!\ doubt)|cannot|\w+n['’]t|can(?!\ be\ (?:bought|had)\ for)|could|may|might|will
              |shall|(?<!as\ )expected|likely|forecast|estimated|used|once(?!\ (?:again|more))|previously|earlier|formerly|if|when
              |before|after|until|while|and|or|but|that|which|must(?!\ be)|nears|neared
              |(?:ris|rose|f[ae]ll|gain|los|drop|climb|jump|sli|surg|add|shed|mov|chang|recover|exceed
                 |top|beat|pass|cross|approach|need|depend|averag|var|differ)\w*)\b)
       [\w.’'~]+){1,4}\ """, re.IGNORECASE | re.VERBOSE)
_IT = re.compile(rf"{_NOT_NAMED}(?:(?<=[Ii]t)['’]s)?")
# "Tallink shares now trade at #": of the share price, as there is no other word.
_OF_A_SHARE = frozenset("share shares stock".split())
_BESIDE_IT = frozenset(
    "it its that this price quote value figure number amount the a an one per of is are now right"
    " s today currently presently current latest market correct verified actual going rate trade trades"
    " trading at costs cost worth fetch fetches remains stays equals exactly still only just actually"
    " i found see get you buyers pay my data says shows reads ticker tag answer live present exact real up to date last"
    " single each every their".split()) | _COMPANY_WORDS | frozenset(" ".join(SOURCE_URLS).split())
# "Shares now change hands at #", "it goes for #": as much as "is". Not "it was at #"
# or "it opens at #".
_PAST = r"(?!indeed|expected)\w+ed|was|were|had|stood|sat|held|sold|went|ran|came"
_OF_ANOTHER_DAY = (r"(?:open|peak|top|bottom|start|begin|target|aim|project|predict|(?<!as\ )expect|forecast|estimat"
                   r"|cap|valu|see|borrow|lend|clos|end|finish|support|resist)\w*")
_AS_GOOD_AS_IS = re.compile(rf"""
    \b(?:is|are)\ (?:(?:\w+ly|now|still|~)\ )*(?!{_OF_ANOTHER_DAY})\w+(?:ed|ing)(?:\ hands)?\ at\ $
    |\b(?!(?:{_PAST}|{_OF_ANOTHER_DAY}|sure)\b)\w+(?:\ (?:hands|in|steady))?\ at\ $
    |\b(?:(?:trad|sell|go|chang)(?:es?|s|ing)?(?:\ hands)?|priced|listed|offered|quoted|yours|available
       |can\ be\ (?:bought|had))\ for\ $""", re.IGNORECASE | re.VERBOSE)
# "Yahoo Finance has it at #", "you can get a share for #".
_IT_IS = re.compile(
    r"\b(?:(?:has|have|puts?|lists?|quotes?) (?:it|them) at|can (?:buy|get) (?:it|one|an?(?: \w+)? share) for"
    r"|makes it) $", re.IGNORECASE)
_BY_THE_WAY = re.compile(
    r"\b(?:in (?:fact|reality|truth)|of course|as (?:ever|always|expected|we speak|things stand)|(?:no|without) doubt"
    r"|for sure|at (?:last|this point)|to be exact|all in all|by now|(?:once |yet )?again|once more"
    r"|indeed|also|then|too|even|though|however|meanwhile)\b", re.IGNORECASE)
_IS = re.compile(r"\b(?:is|are|costs?|remains?|stays?|equals?|fetch(?:es)?|reads?|shows?|says?)\b", re.IGNORECASE)
# "With tax it is #", "analysts say it is #".
_IF_SO = re.compile(r"\b(?:with|including|for(?!\ sure)|if|when|because|due|thanks|what|analysts?|experts?|brokers?)\b", re.IGNORECASE)
# "It is paying #", "it is the low of #", "it is a company worth #".
_SAYS_MORE = re.compile(
    rf"\b(?:the|its|an?(?!\ \w+\ $)|{_PAST}|\w+ing|{_OF_ANOTHER_DAY})\b|{_IF_SO.pattern}", re.IGNORECASE | re.VERBOSE)
# "Up 3% since yesterday", "down from 2022": the amount is not of that day.
_COMPARED_WITH = re.compile(
    r"(?:\b(?:since|than|after|until|before|unlike|versus|vs\.?|(?:compared|relative) (?:with|to))"
    r"|\b(?:up|down|more|less|higher|lower|rose|fell|ris\w+|fall\w*|chang\w+)\b[^#~]* from)"
    r" (?:the |that of )?$", re.IGNORECASE)
# "It is # for a ticket", "# higher", "a # deal", "# up", "# in cash".
_FOR_ANOTHER = re.compile(
    r"# (?:(?:for|per|an?|of|to) (?!shares?\b)|(?:more|less|(?!(?:over|under|after|per|ever)\b)\w+er"
    r"|company|group|firm|deal|programme|program|project)\b"
    r"|(?:up|down|off|short|away|above|below|over|under)\b(?! (?:~|\d|by|on|from|in))"
    r"|in (?:total|all|cash|debt|costs|fees|taxes|sales|revenue|profits?|dividends?|market value)\b)", re.IGNORECASE)
_NO_SHARE_COSTS_IT = re.compile(rf"(?:\b|\d)(?:{SCALE}|[mk])\b", re.IGNORECASE)
# "It closed at #" can well be of the share price. "A ticket is #" is not.
_ABOUT_IT = re.compile(
    r"\b(?:it|shares?|quote|says|shows|traded|clos(?:es|ed|ing))\b", re.IGNORECASE)
_DENIED = re.compile(
    r"(?:\b(?:not|never|no longer)|n['’]t)(?: ~)?"
    r"(?: (?:yet|trading|standing|quoted|priced|valued))?(?: \w+)? $", re.IGNORECASE)
_CALLED_WRONG = re.compile(r"#(?: I \w+)? (?:is|was)(?: wrong| incorrect| not|n['’]t)\b")
_NOT_SAID = re.compile(r"if\b|.*\?$", re.IGNORECASE)
# These say nothing about a figure.
HARMLESS = re.compile(rf"""
    (?:(?i:hi|hello|hey|thanks|thank\ you|sure|yes|ok|okay|of\ course|got\ it|noted|sorry
          |good\ question|you(?:['’]re|\ are)\ right|my\ apologies|i\ apologi[sz]e)[,.!]*\ ?)+
    | (?i:please\ )?(?i:let\ me\ know\ if\ (?:you(?:['’]d\ like|\ want|\ need|\ have)|there['’]s)
          \ (?:anything\ else|more(?:\ detail|\ details)?|(?:any\ )?(?:other\ |more\ )?questions))[.!]
    | (?i:is\ there\ anything\ else\ (?:you\ need|i\ can\ (?:do|help\ (?:you\ )?with)))\?
    | (?:{SAID_BY}|\(?(?i:source):\ {SOURCE}\)?)[.]?
    """, re.VERBOSE)

# Stars, underscores and backticks around words, their HTML, and links.
_MARKS = re.compile(
    r"(?<![\w*`])[*_`]+|(?<=[^\W_])[*_`]+(?![\w*`])(?!\s\d{3}\b)"
    r"|</?(?:b|i|u|em|strong|code|mark|span)\b[^<>\n]{0,80}>"
    r"|\[(?=[^\[\]\n]{1,80}\]\()|(?<=[^\s\[])\]\([^()\s]{1,300}\)", re.IGNORECASE)
# Not after the dot in "Acme Co. Ltd.", "J.P. Morgan", "Acme Inc. was" or "Acme Inc. EPS".
_FIGURE_NEXT = rf"(?=\s+(?:[~(]|(?:{_KIND}|{_WHAT}|[QH]\d|\d{{4}})\b))"
_SENTENCE_END = re.compile(
    r"(?<=[.!?])(?<!\bCo\.)(?<!\b[A-Z]\.)"
    rf"(?!(?:(?<=\b(?:Inc|Ltd|Plc|LLC)\.)|(?<=\bCorp\.)){_FIGURE_NEXT})"
    r"\s+(?=[^a-z])|(?<!\s)\s*\n\s*")
DOT_IN_A_SENTENCE = re.compile(
    r"(?:\.(?=\s+[a-z])|(?<=\bCo)\.(?=\s)|(?<=\b[A-Z])\.(?=\s)"
    rf"|(?:(?<=\b(?:Inc|Ltd|Plc|LLC))|(?<=\bCorp))\.{_FIGURE_NEXT})")
# At the beginning of "Quarterly revenue was #" a word has a capital, too.
_ALSO_AN_ADJECTIVE = re.compile(
    r"\w+(?:ed|ly|al|ing|ary|ory|est|ive|ble|ous)|core|record|total|overall|median|mean|target"
    r"|maximum|minimum|forecast|consensus|interim|peak|spot|base|new|old|last|next|previous|prior")
# Amounts that add up over time need to know for how long. The others are of a day.
_ADDS_UP = frozenset({"company_financials", "economic_indicator"})
_A_PERIOD = re.compile(r"\d{4}(?:-(?:\d\d|[qh]\d))?")
_A_DAY = re.compile(r"\d{4}-\d\d-\d\d")


@dataclass(frozen=True)
class Figure:
    """What an amount is the value of. "" for what is not said."""
    topic: str = ""       # "company_financials"
    measure: str = ""     # which figure of that topic: "net_profit"; "" for a price
    subject: str = ""     # whose: "tallinna_sadam"
    day: str = ""         # "2022-04-14"; see notation.split_days
    form: str = field(default="", compare=False)    # see `same_company`
    called: str = field(default="", compare=False)  # "Tallinna Sadam"
    is_sure: bool = field(default=True, compare=False)
    is_asked: bool = field(default=False, compare=False)
    is_aside: bool = field(default=False, compare=False)

    @property
    def is_complete(self) -> bool:
        """Whether it is said which figure, whose, and of which day."""
        when = _A_PERIOD if self.topic in _ADDS_UP else _A_DAY
        return bool(self.topic and self.subject and when.fullmatch(self.day))

    @property
    def is_per_share(self) -> bool:
        """Whether it is a figure of one share, and no total."""
        return self.topic == "share_price" or self.measure.endswith(("per_share", "eps"))

    def can_be(self, other: Figure) -> bool:
        """Whether what is said here, apart from the day, fits another figure."""
        return (self.subject in ("", other.subject) and same_company(self.form, other.form)
                and (not self.topic or (self.topic, self.measure) == (other.topic, other.measure)))

    def completed(self, other: Figure) -> Figure:
        """With what the other says, where this one says nothing."""
        is_fuller = self.subject == other.subject and len(other.form) > len(self.form)
        return replace(
            self, topic=self.topic or other.topic,
            measure=self.measure if self.topic else other.measure,
            subject=self.subject or other.subject, day=self.day or other.day,
            form=full_form([self.form, other.form]) if self.subject in ("", other.subject) else self.form,
            called=other.called if is_fuller else self.called or other.called)


class Said(NamedTuple):
    """What one plain sentence says."""
    figure: Figure
    is_now: bool = False        # "is", and not "was"
    per_share: bool = False     # "€0.20 per share"


class Sentence(NamedTuple):
    outline: str                # "Tallink share price was # on ~."
    days: list[str]
    amounts: list[re.Match]


def _without_marks(text: str) -> tuple[str, list[int]]:
    """The text without Markdown, and where each letter of it stands in the text."""
    where: list[int] = []
    end = 0
    for mark in _MARKS.finditer(text):
        where += range(end, mark.start())
        end = mark.end()
    where += range(end, len(text))
    return "".join(text[index] for index in where), where


def without_marks(text: str) -> str:
    """The text without Markdown."""
    return _without_marks(text)[0]


def sentences_of(text: str) -> list[Sentence]:
    """The sentences of a text in the form that the shapes are for."""
    amounts, days = amounts_in(text), days_written(text)
    marks = [(*amount.span(), "#") for amount in amounts]
    marks += [(start, start + len(written), "~") for start, written, _ in days]
    outline, end = "", 0
    for start, stop, mark in sorted(marks):
        outline += re.sub("[#~]", "§", text[end:start]) + mark
        end = stop
    outline += re.sub("[#~]", "§", text[end:])
    found = []
    for part in _SENTENCE_END.split(outline):
        some_days, days = days[:part.count("~")], days[part.count("~"):]
        some_amounts, amounts = amounts[:part.count("#")], amounts[part.count("#"):]
        if part.strip():
            found.append(Sentence(" ".join(part.split()), [day for _, _, day in some_days], some_amounts))
    return found


def _key(words: str) -> str:
    """Words as they stand in the key of a belief: "novo_nordisk_as". No release
    before this one kept names of companies, so none are stored in another way."""
    return "_".join(re.findall(r"[^\W_]+", re.sub(r"[.'’]", "", words).lower()))


def figure_said(match: re.Match, days: list[str]) -> Optional[Said]:
    """What a sentence of one of the shapes says. None if that is not clear."""
    groups = match.groupdict()
    names = [groups[name] for name in ("name", "whose", "only", "for_whom") if groups.get(name)]
    if len(names) > 1 or len(set(days)) > 1:
        return None
    figure = Figure(day=days[0] if days else "")
    if names:
        called = re.sub(r"['’]s?$", "", names[0])
        words = _key(called).split("_")
        subject, form = name_and_form("_".join(words))
        # "The Group's", "The Bank's" and "Quarterly" are no names of a company,
        # and "Tallink's Silja" is not clear.
        if not set(words) - _COMPANY_WORDS or re.search(r"['’]s?\ ", called) or groups.get("name") and (
                all(map(_ALSO_AN_ADJECTIVE.fullmatch, subject.split("_"))) if called == names[0]
                else groups["the"] and len(words) == 1):
            return None
        figure = replace(figure, subject=subject, form=form, called=called)
    per_share = bool(groups.get("per_share"))
    if groups.get("what"):
        what = " ".join(groups["what"].lower().split())
        kinds = [kind for kind in dict.fromkeys(f"{groups['kind']} {groups['kind_after']}".lower().split())
                 if kind not in _NO_OTHER_KIND]
        topic = _topic_hint_for(what)
        if topic == "share_price":
            what = ""
        elif (groups["each"] or per_share) and what != "eps":
            what = f"{what} per share"
        figure = replace(figure, topic=topic, measure="_".join([*kinds, *what.split()]))
    is_now = groups.get("now") or "current" in (groups.get("kind") or "").lower()
    return Said(figure, bool(is_now), per_share)


def _read(text: str, shape: re.Pattern) -> list[Said]:
    """What the sentences of a text say. [] unless all of them are plain."""
    found = []
    for sentence in sentences_of(text):
        if HARMLESS.fullmatch(sentence.outline):
            continue
        match = shape.fullmatch(sentence.outline)
        said = figure_said(match, sentence.days) if match else None
        if said is None:
            return []
        found.append(said)
    return found


def named_figure(text: str) -> Optional[Figure]:
    """The figure that a few words name: "Tallink share price for Q3 2024"."""
    said = _read(text, _NAMED_FIGURE)
    return said[0].figure if len(said) == 1 else None


def figures_of(
    text: str, question: Optional[str] = None,
) -> list[tuple[re.Match, Optional[Figure]]]:
    """Every amount in a text, with what it is the value of. It is ``is_sure`` only
    if the text is plain, and leaves out nothing but what a plain question says.
    The question is None if it is not known what was asked."""
    asked = _read(question, _QUESTION) if question else []
    asked_for = asked[0] if len(asked) == 1 else None
    said = _read(text, _STATEMENT)
    figures = [_with_question(one, asked_for, question, alone=len(said) == 1) for one in said]
    if figures and all(
            figure and figure.topic and figure.subject and figure.day for figure in figures):
        # "Porsche" is perhaps the "Porsche AG" of another sentence, or not.
        is_sure = all(figure.is_complete for figure in figures) and not any(
            one.subject == other.subject and bool(one.form) != bool(other.form)
            for one, other in combinations(figures, 2))
        return [(amount, replace(figure, is_sure=is_sure))
                for amount, figure in zip(amounts_in(text), figures)]
    asked_about = [asked_for.figure] if asked_for else [
        replace(figure, day="".join(sentence.days[:1]))
        for sentence in sentences_of(question or "") for _, figure in _figures_inside(sentence)]
    return _glimpses(text, asked_about[0] if len(asked_about) == 1 else None, question or "")


def _with_question(
    said: Said, asked: Optional[Said], question: Optional[str], *, alone: bool,
) -> Optional[Figure]:
    """What a sentence says, completed from the question that it answers."""
    figure, is_now = said.figure, said.is_now
    if asked and alone and figure.can_be(asked.figure):
        if said.per_share and not asked.figure.is_per_share:
            return None
        figure, is_now = figure.completed(asked.figure), is_now or asked.is_now
    elif not figure.day and question and days_in(question):
        return None         # is it of that day?
    if asked and figure.topic == asked.figure.topic and figure.measure != asked.figure.measure:
        return None         # asked for the average, and it does not say that it is none
    if question and figure.subject and not figure.form and re.search(
            rf"_{re.escape(figure.subject)}_(?:{'|'.join(_FORMS)})_", f"_{_key(question)}_"):
        return None         # "Is Porsche SE a holding? What was the price?"
    # "Tallink's share price was €0.65": the last one, if nobody asked for another.
    if not figure.day and (is_now or asked or question == ""):
        figure = replace(figure, day=today().isoformat())
    return figure


def _figures_inside(sentence: Sentence) -> list[tuple[re.Match, Figure]]:
    """The figures that a sentence names, however it goes on. Of which day is not said."""
    found = [(match, figure_said(match, []))
             for match in _FIGURE_INSIDE.finditer(sentence.outline)]
    return [(match, said.figure) for match, said in found if said and said.figure.subject]


def _as_written(subject: str) -> str:
    """The name of a company in its key, as a pattern for the name in a text."""
    return r"[\W_]+".join(map(re.escape, subject.split("_")))


def _as_called_in(sentence: Sentence, guess: Figure) -> Figure:
    """The figure asked for, of the company with the form that a sentence gives it:
    "Porsche SE trades at #" is not of Porsche AG."""
    # "As" can begin a sentence, and "as of today" follow a name.
    of_it = r"(?:plc|(?!As\b)[A-Z][\w.]*)"
    for name in re.finditer(
            rf"(?:\b{of_it}\ )?\b(?i:{_as_written(guess.subject)})\b(?:,?\ (?:&\ )?{of_it})*", sentence.outline):
        form = full_form(_FORMS.get(word, "") for word in _key(name[0]).split("_"))
        if form:
            is_same = same_company(form, guess.form)
            return replace(guess, form=full_form([form, guess.form]) if is_same else form,
                           called=guess.called if is_same else name[0])
    return guess


def _names_another(sentence: Sentence, known: set[str]) -> bool:
    """Whether a sentence has a name that is not known: "Nordea shares are at #".
    "Sadly, it is at #" and "once again it is at #" name nobody."""
    said = re.sub(r"^(?:\w+ly|Correction:|Indeed|Again|Once|Yet|Even|Still|Well|Right|According) (?=[a-z]+\b(?<! is))", "",
                  sentence.outline)
    return any(
        word[0].isupper() and _key(word) not in known and not re.fullmatch(_NO_NAME, word)
        and not _ABOUT_IT.fullmatch(word) and not _topic_hint_for(word)
        for word in re.findall(r"[^\W_]+(?!\w|,)", said))


def _is_present_price(before: str, its_own: set[str]) -> bool:
    """Whether the words before an amount give it as the price of today: "in fact, it
    is certainly #", "Tallink shares now change hands at #"."""
    before = before.rsplit("#")[-1]       # "It is #, and it is certainly #."
    before = re.sub(r"\b(it|that|this|they)['’](?:s|re)\b", r"\1 is", before, flags=re.IGNORECASE)
    before = _AS_GOOD_AS_IS.sub(" is ", _IT_IS.sub("it is ", before))
    subject = re.search(rf"\b(?:(it|that|this|they)|price|value|quote|figure|{'|'.join(its_own)})\b", before, re.IGNORECASE)
    verb = subject and _IS.search(before, subject.end())
    if not verb or _SAYS_MORE.search(before, subject.end()) or _IF_SO.search(before, 0, subject.start()):
        return False
    # "The dividend per share is #", "Tallink's target is #": of something else.
    lead = re.split(r"[,;:–—]|\b(?:and|but|or|so|then|while|although)\b", before[:subject.start()], flags=re.IGNORECASE)[-1]
    lead += _BY_THE_WAY.sub("", before[subject.end():verb.start()])
    return bool(subject[1]) or all(
        word in its_own | _BESIDE_IT or word.endswith("ly") for word in _key(re.sub("['’]s", "", lead)).split("_") if word)


def _days_of(sentence: Sentence) -> list[tuple[int, str]]:
    """The days in a sentence and their places, without those that something is
    only compared with."""
    return [(mark.start(), day) for mark, day in zip(re.finditer("~", sentence.outline), sentence.days)
            if not _COMPARED_WITH.search(sentence.outline, 0, mark.start())]


def _day_beside(sentence: Sentence, place: int) -> str:
    """The day of an amount: "it closed at # yesterday", "yesterday it closed at #"."""
    after, before = "", ""
    for at, day in _days_of(sentence):
        if at > place and re.fullmatch(r"# (?:\(|on |in )?", sentence.outline[place:at]):
            after = day
        elif at < place and re.fullmatch(r"~(?:['’]s\b|,)?[^~#,;()]*", sentence.outline[at:place]):
            before = day
    return (after or before).replace(VAGUE, "")


def _as_another_amount(guess: Figure, sentence: Sentence, place: int, is_it: bool) -> Figure:
    """The figure asked for, as what an amount is perhaps the value of. With whether
    it can well be another amount, and whether it may be of something else. `is_it`
    tells whether "it" is the figure asked for."""
    plain = _STATEMENT.fullmatch(sentence.outline)
    said = figure_said(plain, []) if plain else None
    if said and not said.figure.can_be(guess):
        said = None
    before = sentence.outline[:place]
    words = set(_key(before).split("_")) - {""}
    its_own = _OF_A_SHARE | set(guess.subject.split("_"))
    known = its_own | _BESIDE_IT
    is_for_another = bool(_FOR_ANOTHER.match(sentence.outline, place)) or _names_another(sentence, known)
    is_all_of_it = bool(words) and not is_for_another and (words <= known or _is_present_price(before, its_own))
    is_past = guess.day not in ("", today().isoformat())
    is_the_value = (
        # "It was #" is the profit of last year, but not the price of today.
        is_it and bool(said and (said.is_now or is_past) or is_all_of_it)
        # "Nordea rose, too. Its shares trade at #."
        or is_all_of_it and bool(words & its_own) and not words & {"its", "their"})
    return replace(guess, is_asked=not is_the_value, is_aside=is_for_another or not (
        said or is_all_of_it or _topic_hint_for(sentence.outline) == guess.topic
        or _ABOUT_IT.search(sentence.outline)))


def _glimpses(
    text: str, asked: Optional[Figure], question: str,
) -> list[tuple[re.Match, Optional[Figure]]]:
    """What the amounts of a text that is not plain are perhaps the values of: of
    the figure that the sentence names beside it, or of the one that was asked for."""
    found: list[tuple[re.Match, Optional[Figure]]] = []
    now = today().isoformat()
    if ({day for sentence in sentences_of(text) for _, day in _days_of(sentence)}
            | days_in(question)) - {now}:
        now = ""
    day_asked = asked.day if asked else ""
    # "The stock goes for #", "Novo Nordisk hit #".
    its_own = asked and re.compile(rf"\b(?:shares?|stock|quote|buyers|{_as_written(asked.subject)})\b", re.IGNORECASE)
    is_it, are_shares = True, False
    for sentence in sentences_of(text):
        guess = asked and _as_called_in(sentence, replace(asked, day=day_asked or now, is_sure=False))
        places = [place.start() for place in re.finditer("#", sentence.outline)]
        they = [*re.finditer(r"\bthey\b", sentence.outline, re.IGNORECASE)]
        names = [*_IT.finditer(sentence.outline, 0, 40), *they, *_FIGURE_INSIDE.finditer(sentence.outline),
                 *(its_own.finditer(sentence.outline) if its_own else ())]
        values = [place for place in places if not _NOT_SAID.match(sentence.outline)
                  and not _CALLED_WRONG.match(sentence.outline, place)
                  and (_GIVEN_AS_IT.search(sentence.outline, max(0, place - 40), place)
                       and not _DENIED.search(sentence.outline, max(0, place - 40), place)
                       or any(_SAID_OF_IT.fullmatch(sentence.outline, name.end(), place) for name in names))]
        seen: dict[int, Figure] = {}
        named, start = _figures_inside(sentence), 0
        for number, (match, figure) in enumerate(named):
            stop = named[number + 1][0].start() if number + 1 < len(named) else len(sentence.outline)
            beside = ([place for place in values if match.end() <= place < stop]
                      or [place for place in values if start <= place < match.start()][::-1])
            if beside:
                # "€5 million in 2023, after €4 million the year before": of 2023.
                last = max([0, *(place for place in places if place < beside[0])])
                following = min([len(sentence.outline), *(place for place in places if place > beside[0])])
                days = ([day for at, day in _days_of(sentence) if last <= at < following][:1]
                        or [day for at, day in _days_of(sentence) if at < last][-1:])
                seen[beside[0]] = replace(figure, day="".join(days) or day_asked or now, is_sure=False)
            start = match.end()
        for amount, place in zip(sentence.amounts, places):
            figure = seen.get(place)
            is_too_much = asked and asked.topic == "share_price" and _NO_SHARE_COSTS_IT.search(amount.group())
            if guess and not figure and place in values and not is_too_much:
                figure = _as_another_amount(guess, sentence, place, is_it and (are_shares or not they or "shares" in sentence.outline))
                figure = replace(figure, day=_day_beside(sentence, place) or figure.day)
            found.append((amount, figure))
        if asked and _names_another(sentence, _BESIDE_IT | set(asked.subject.split("_"))):
            is_it = False
        elif asked and places:
            figure = found[-1][1]
            is_it = bool(figure and figure.can_be(asked) and not figure.is_aside)
        elif its_own and its_own.search(sentence.outline):
            is_it = True
        are_shares = "shares" in sentence.outline.lower()
    return found


# ── Claims ───────────────────────────────────────────────────────────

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
    out: list[FactualClaim] = []
    draft, where = _without_marks(draft)
    days = days_written(draft)

    # Currency / numeric matches anchor the claim
    for m, figure in figures_of(draft, without_marks(question or "")):
        window = _nearby_window(draft, m.span(), radius=120)
        src_match = _SOURCE_PHRASE.search(window)
        attributed_source = ""
        if src_match:
            attributed_source = next(
                (g for g in src_match.groups() if g), ""
            ).strip()
        attributed_date = date_phrase(
            day for day in days if m.start() - 120 <= day[0] <= m.end() + 120)
        figure = figure or Figure(topic=_topic_hint_for(window), is_sure=False)
        out.append(FactualClaim(
            text=m.group(0),
            kind=ClaimKind.NUMERIC_PRICE,
            span=(where[m.start()], where[m.end() - 1] + 1),
            normalized_value=amount_at(m[0], (0, len(m[0]))),
            attributed_source=attributed_source,
            attributed_date=attributed_date,
            topic_hint=figure.topic,
            measure=figure.measure,
            subject=figure.subject,
            day=figure.day,
            form=figure.form,
            called=figure.called,
            is_sure=figure.is_sure,
            is_asked=figure.is_asked,
            is_aside=figure.is_aside,
        ))

    return out


def has_high_stakes_claims(draft: str) -> bool:
    """Quick predicate: any claim in the draft requires backing?"""
    return any(c.is_high_stakes() for c in extract_claims(draft))
