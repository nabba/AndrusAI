"""Correction capture — detect "actually it's X" patterns + persist them.

Two responsibilities:
  1. Detect that a user's message corrects a prior bot response.
  2. Synchronously persist the correction:
        - upsert a verified belief (evidence_sources=['user_correction'])
        - supersede contradicting prior beliefs
        - register a source URL if the user named one
        - append to narrative audit (Phase 3) for an immutable record

Synchronous on purpose: the failure mode this fixes is "I'll remember
this" followed by silent forgetting. We block the next turn until the
write has either succeeded or hit the configured timeout.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Optional

from .belief_adapter import BeliefAdapter, GroundedBelief
from .claims import (
    ClaimKind, FactualClaim, Figure, full_form, names_someone, plain_words, same_company,
    without_dots_in_names, without_topics)
from .notation import (
    ABOUT, CODES, MINUS, SCALE, amount_at, amounts_in, currency_of, days_in, days_written,
    equal_amounts, far_apart, same_amount, whole_amount)
from .source_registry import SourceRegistry

logger = logging.getLogger(__name__)

# How often a correction looks whether another one was stored at the same time.
_LOOKS = 4


class _UnclearCompany(ValueError):
    """The value can be that of several companies."""


# ── Detection patterns (deterministic; LLM disambiguation optional) ─

# Enough to find an amount. `whole_amount` says where it starts and ends.
_NUMBER = r"\b\d[\d.,]*"
_MONEY = (rf"(?:{MINUS}|(?:minus|negative)\s+)?(?:(?:[€$£¥]|\b(?:{CODES})\b)\s*{MINUS}?\d[\d.,]*"
          rf"|{_NUMBER}(?:\s*(?:{SCALE}|[kmb])\b)?\s*(?:[€$£¥]|(?:{CODES})\b))")

_CORRECTION_PATTERNS = [
    # Permissive marker-form: "actually <anything> <currency>"
    # Handles "actually it's €0.595", "in fact 0.595 EUR", "no, €0.595"
    re.compile(
        r"\b(?:actually|in\s+fact|no,?|nope|wrong)\b[^.\n]{0,60}?"
        rf"({_MONEY})",
        re.IGNORECASE,
    ),
    # "I see/think/know that the price is X" — explicit knowledge claim
    re.compile(
        r"\bI\s+(?:see|think|know|believe)\b[^.\n]{0,80}?"
        r"(?:price|value|amount|figure|number|cost)\s+(?:is|was)\s+"
        rf"({_MONEY}|{_NUMBER})",
        re.IGNORECASE,
    ),
    # "it's actually 0.595" / "that's really €0.595"
    re.compile(
        r"(?:it'?s|that'?s)\s+(?:actually|really)\s+"
        rf"({_MONEY})",
        re.IGNORECASE,
    ),
    # "the correct/actual figure is X"
    re.compile(
        r"\b(?:correct|actual|right|real)\s+(?:price|figure|value|number|amount)\s+"
        rf"(?:is|was)\s+({_MONEY}|{_NUMBER})",
        re.IGNORECASE,
    ),
]


# Source-registration patterns: "you can get this from <source>"
_SOURCE_HINT_PATTERNS = [
    re.compile(
        r"\b(?:you\s+can\s+get|get\s+this|fetch|use|try)\b[^.]{0,80}?"
        r"\b(?:from|on|at)\s+([A-Z][\w\s]{2,40}(?:\s+(?:homepage|website|page|site|exchange))?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:source|reference)\s*[:=]\s*([A-Z][\w\s]{2,60})",
        re.IGNORECASE,
    ),
]


# Map well-known source phrases to canonical URLs. Extend as encountered.
_SOURCE_URL_MAP = {
    "tallinn stock exchange": "https://nasdaqbaltic.com/",
    "nasdaq baltic":          "https://nasdaqbaltic.com/",
    "nasdaqbaltic":           "https://nasdaqbaltic.com/",
    "yahoo finance":          "https://finance.yahoo.com/",
    "google finance":         "https://www.google.com/finance/",
    "bloomberg":              "https://www.bloomberg.com/",
    "reuters":                "https://www.reuters.com/",
    "stockopedia":            "https://www.stockopedia.com/",
}


SOURCE_WORDS = frozenset(word for name in _SOURCE_URL_MAP for word in name.split())


def _resolve_source_to_url(name: str) -> Optional[str]:
    norm = re.sub(r"\s+homepage$|\s+website$|\s+page$|\s+site$",
                  "", name.strip().lower())
    if norm in _SOURCE_URL_MAP:
        return _SOURCE_URL_MAP[norm]
    # Partial match
    for key, url in _SOURCE_URL_MAP.items():
        if key in norm or norm in key:
            return url
    return None


# ── What is corrected ────────────────────────────────────────────────

# Between "no" or "actually" and the value a correction only says that this is
# the value. "I have no more than €500" and "it's not €0.65" say other things.
_LINKING_WORDS = frozenset(
    "actually in fact no nope wrong really sorry i see think know believe it"
    " that this the a s is was were be on of for at as about around only exactly"
    " just price value amount figure number cost correct actual right real share"
    " stock closing net gross operating average annual quarterly total".split()
)
_WHOSE_VALUE = re.compile(r"\s+(?:for|of|at|is|was)\s+([^\W\d_][\w&-]*)")


def _states_the_value(message: str, match: re.Match, prior_response: str) -> bool:
    from .claims import _NOT_A_NAME, is_called_wrong, is_exact_value
    value = whole_amount(message, match.span(1))
    if (not is_exact_value(message, value) or is_called_wrong(message, value)
            or _gives_another_value(message, value, prior_response)):
        return False
    between = plain_words(message[match.start():value[0]])
    known = _LINKING_WORDS | _name_words(prior_response)
    # With a capital it can be a name, but "Actually NOT €0.65" has none.
    return all(
        word.lower() in known
        or (word[0].isupper() and not _NOT_A_NAME.fullmatch(word))
        for word in re.findall(r"[^\W\d_]+", between)
    )


# What may stand beside a correction, next to linking words. "#" is an amount.
# Anything else can take the correction back ("or so I heard"), or make it one of
# another figure ("before the split", "That is without tax.").
_SOURCES = "|".join(r"\s+".join(name.split()) for name in _SOURCE_URL_MAP)
_BESIDE = re.compile(rf"""
    (?:(?:please|pls|just)\s+)*
        (?:note|remember|save|store|keep|correct|fix|update|change|use|learn|record)
        (?:\s+(?:it|that|this|the|your|my|answer|figure|price|value|number|memory|notes?
              |records?|for|next|time|from|on|in|future|one|correct|right|{_SOURCES}))*
    |i(?:['’]ve|\s+have)?\s+(?:just\s+|also\s+)?(?:double[\s-]?)?(?:checked|verified|looked)
        (?:\s+(?:it|that|this|up|again|myself|twice|there|on|at|with|in|the|website
              |homepage|exchange|report|now|{_SOURCES}))*
    |(?:i(?:['’]m|\s+am)\s+)?(?:(?:quite|very|pretty|absolutely|completely|100\s?%)\s+)*
        (?:sure|certain)(?:\s+(?:of|about)\s+(?:it|that|this))?
    |for\s+sure|(?:trust|believe)\s+me|definitely|certainly
    |(?:no|without\s+a)\s+doubt(?:\s+about\s+(?:it|that|this))?
    |(?:i\s+(?:already\s+)?|you\s+(?:just\s+)?)
        (?:said|told\s+(?:you|me)|mentioned|wrote|gave|quoted|claimed)
        (?:\s+(?:me|you|it|that|this|was|is|the|price|\#|before|earlier|already))*
    |(?:you(?:['’](?:re|ve))?|your)(?:\s+(?!(?:not|never|if)\b)[^\W_]+){{0,6}}?
        \s+(?:wrong|incorrect|mistaken|outdated)
        (?:\s+(?:day|date|figure|price|number|value|amount|company|share|stock|one
              |about|that|this|it|there))*
    |(?:that|this|it|\#|the\s+\#\s+you\s+(?:gave|said))(?:['’]s|\s+(?:is|was))
        \s+(?:wrong|incorrect|outdated|not\s+(?:right|correct|true))
    |(?:(?:that|this|it)(?:\s+(?:is|was))?\s+)?(?:not|instead\s+of|rather\s+than)
        \s+(?:(?:the|at)\s+)?\#
    |(?:that|this|it)\s+(?:is|was)n['’]t\s+(?:(?:the|at)\s+)?\#
    |why\s+\#|(?:where|why|how)\s+(?:did|do|have)\s+you(?:\s+(?:[^\W_]+|\#))+
    |(?:(?:see|source|according\s+to|per|via|from|on|at|check)\s+)?(?:the\s+)?
        (?:{_SOURCES}|(?:annual|quarterly|interim|financial)\s+report)
        (?:\s+(?:homepage|website|page|site|data|exchange))*
    |(?:up|down)\s+\#|despite\s+(?:the|its|their|a)\s+\w+|now
    |(?:my\s+)?source
    |thank(?:s|\s+you)(?:\s+(?:a\s+lot|very\s+much|for\s+(?:the|your)\s+\w+))?
    |(?:good|great|nice|fine)(?:\s+(?:work|job|answer|summary|start|point|morning|evening))?
    |cheers|hi|hello|hey|ok(?:ay)?|well|yes
    """, re.VERBOSE | re.IGNORECASE)
# Said after the correction it can be about the correction.
_TAKES_BACK = re.compile(
    r"(?:that|this|it)(?:['’]s|\s+(?:is|was))\s+(?:wrong|incorrect|outdated"
    r"|not(?!\s+(?:at\s+)?\#))\b", re.IGNORECASE)
# Another sentence can also ask for something. It says nothing of the value.
_ASKS_FOR_SOMETHING = re.compile(r"""
    (?:(?:and|so|but|ok(?:ay)?|also|now|then|next|anyway|sorry|please|hey|hi|hello)[\s,]+)*
    (?:(?:can|could|would|will)\s+(?:you|we|i)\b
      |(?:redo|recalculate|recompute|repeat|rewrite|try|give|show|tell|send|make|compare
         |continue|update|fix|correct|change|write|draw|explain|summari[sz]e|remember|save
         |note)\b
      |(?:what(?!\s+if\b)|where|when|who|why|how|which)\b(?=.*\?))
    """, re.VERBOSE | re.IGNORECASE)
# "Please fix the price of May 2" can say which figure was meant, "show me" not.
_ASKS_TO_CHANGE = re.compile(
    r"\b(?:redo|recalculate|recompute|repeat|rewrite|write|update|fix|correct|change"
    r"|remember|save|note)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(
    r"[,.;:!?()]|\s[-–—]\s|\b(?:and|but|because|so|since|as|while|though)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?]+(?:\s+|$)|\n+")
_BEFORE_VALUE = _LINKING_WORDS | {"#"}
_AFTER_VALUE = (_LINKING_WORDS | {"day", "time", "then", "back", "per", "each", "#"}) - {
    "no", "nope", "wrong", "sorry", "around", "about", "see", "think", "believe",
    "net", "gross", "operating", "average", "annual", "quarterly"}

# What takes a correction back, or asks about it, in another sentence too. It is
# better to be told again than to keep a guess.
_DOUBT = re.compile(
    r"(?:\b(?:not|cannot|never|hardly)|n['’]t)\s+(?:\w+\s+){0,2}?(?:sure|certain|confident"
    r"|know|remember|recall|say|tell|verified|confirmed|checked|official|quote|trust"
    r"|mistaken|100)\b"
    r"|\b(?:unsure|uncertain|unverified|unconfirmed|maybe|perhaps|possibly|probably"
    r"|likely|presumably|supposedly|allegedly|apparently|seemingly|hypothetical(?:ly)?"
    r"|guess(?:ing|ed)?|suppose|assum(?:e|ing)|suspect|(?<!no )(?<!a )doubt|no\s+idea"
    r"|rumou?rs?|heard|from\s+memory|memory\s+serves|or\s+something|joking|kidding"
    r"|pretend|for\s+example|let['’]?s\s+say|(?<!you )(?:could|may|might)\s+(?:be|have)"
    r"|if\s+(?:i|it|that|this|my)|unless|whether|correct\s+me|(?:check|verify|confirm)\s+"
    r"(?:it|that|this)|wait|scratch\s+that|never\s*mind|oops|typo|instead(?!\s+of)"
    r"|(?:forget|ignore|disregard|drop|cancel|undo|delete|remove)\s+(?:it|that|this|my|what)"
    r"|my\s+(?:mistake|bad)|i(?:['’]m|\s+(?:am|was))\s+wrong|misread"
    r"|made\s+(?:it|that|this)\s+up|take\s+(?:it|that)\s+back)\b"
    r"|\b(?:is|was)\s+(?:it|that|this)\s+(?:not\s+)?[#\d]", re.IGNORECASE)


def _outline(message: str) -> str:
    """The message with "#" for every amount and blanks for every day. What is
    left stands where it stood."""
    letters = list(message)
    for start, written, _ in days_written(message):
        letters[start:start + len(written)] = " " * len(written)
    for amount in amounts_in(message):
        letters[slice(*amount.span())] = "#".ljust(len(amount[0]))
    return "".join(letters)


def _is_sure_and_clear(message: str, match: re.Match, prior_response: str) -> bool:
    """Whether everything beside the correction is understood, and leaves the
    value as it is. In "€0.65 seems off" or "€0.65, before tax" it does not."""
    from .claims import _COMPANY_WORDS
    outline, value = _outline(message), whole_amount(message, match.span(1))
    if _DOUBT.search(outline) or _is_called_wrong_elsewhere(message, value):
        return False
    begin = 0
    for stop in [*_SENTENCE_END.finditer(outline), None]:
        end, mark = (stop.start(), stop[0]) if stop else (len(outline), "")
        said = outline[begin:end]
        if begin <= value[0] < end:
            clear = ("?" not in mark
                     and _is_understood(outline[begin:value[0]],
                                        _BEFORE_VALUE | _COMPANY_WORDS, prior_response)
                     and _is_understood(outline[value[1]:end], _AFTER_VALUE, prior_response))
        else:
            later = begin > value[0]
            clear = (
                _is_understood(said, _AFTER_VALUE if later else _BEFORE_VALUE, prior_response)
                and "?" not in mark and not (later and _TAKES_BACK.search(said))
                or _ASKS_FOR_SOMETHING.match(said.strip() + mark) is not None
                and not re.search(r"\d", said))
        if not clear:
            return False
        begin = stop.end() if stop else end
    return True


def _is_understood(text: str, known: frozenset[str], prior_response: str) -> bool:
    """Whether every clause of a text is one that may stand beside a correction."""
    known = known | _name_words(prior_response)
    return all(
        _BESIDE.fullmatch(" ".join(clause.split()))
        or all(word.lower() in known
               for word in re.findall(r"[^\W_]+|[#%‰]", without_topics(clause)))
        for clause in _CLAUSE_END.split(text))


def _is_called_wrong_elsewhere(message: str, value: tuple[int, int]) -> bool:
    """Whether the message gives the same amount again, and calls it wrong there."""
    from .claims import is_called_wrong
    return any(equal_amounts(other[0], message[slice(*value)])
               and is_called_wrong(message, other.span()) for other in amounts_in(message))


def _repeats_the_answer(figure: Figure, value: str, prior_response: str) -> bool:
    from .claims import figures_of
    # "No, Porsche AG was €85" says more than "Porsche was €85".
    return any(said == figure and same_company(said.form, figure.form)
               and full_form([said.form, figure.form]) == said.form
               and equal_amounts(amount[0], value)
               for amount, said in figures_of(prior_response))


def _in_the_currency_of(prior_response: str, value: str) -> str:
    """The value with its currency, or "" if that is not clear."""
    if currency_of(value):
        return value
    currencies = {currency_of(said[0]) for said in amounts_in(prior_response)}
    return f"{value} {currencies.pop()}" if len(currencies) == 1 else ""


def _gives_another_value(
    message: str, value: tuple[int, int], prior_response: str,
) -> bool:
    """Whether a second amount in the message could be the right one as well:
    "it was €0.595, €0.71". Not one that it calls wrong, or the answer's own."""
    from .claims import is_called_wrong, is_exact_value
    known = [message[slice(*value)], *(said[0] for said in amounts_in(prior_response))]
    return any(
        is_exact_value(message, other.span())
        and not is_called_wrong(message, other.span())
        and not any(same_amount(other[0], amount) for amount in known)
        for other in amounts_in(message))


def _name_words(text: str) -> set[str]:
    from .claims import subjects_in
    return {word for name in subjects_in(text) for word in name.split("_")}


def _names_another(message: str, value: re.Match, prior_response: str) -> bool:
    """Whether the message names someone whose figure the answer did not give,
    in a place where `subjects_in` does not look: "no, Nordea was €9.10"."""
    from .claims import _COMPANY_WORDS, _NOT_A_NAME
    known = (_LINKING_WORDS | _COMPANY_WORDS | _name_words(message)
             | _name_words(prior_response) | SOURCE_WORDS)
    whose = _WHOSE_VALUE.match(message, whole_amount(message, value.span(1))[1])
    if whose and not (whose[1].lower() in known or _NOT_A_NAME.fullmatch(whose[1])):
        return True
    return names_someone(message, known)


def _without_requests(message: str, value: re.Match, *, also_to_change: bool) -> str:
    """The message without the other sentences that ask for something. In "It was
    €86. What was it on May 2?" the €86 is not of May 2. The rest stands where
    it stood."""
    kept, begin = "", 0
    for stop in [*_SENTENCE_END.finditer(message), None]:
        end = stop.end() if stop else len(message)
        said = message[begin:end]
        if (not begin <= value.start(1) < end and _ASKS_FOR_SOMETHING.match(said.strip())
                and (also_to_change or not _ASKS_TO_CHANGE.search(said))):
            said = "\n" * len(said)
        kept, begin = kept + said, end
    return kept


def _figure_corrected(
    message: str, value: re.Match, prior_response: str,
) -> Optional[Figure]:
    """Which figure the user corrects. None unless it is clear."""
    texts = {_without_requests(message, value, also_to_change=change) for change in (True, False)}
    figure, *others = (_figure_said(text, value, prior_response) for text in texts)
    same = all(
        figure == other and (not figure or (figure.form, figure.form_elsewhere)
                             == (other.form, other.form_elsewhere)) for other in others)
    return figure if same else None


def _figure_said(
    message: str, value: re.Match, prior_response: str,
) -> Optional[Figure]:
    """Which figure it is: what the user says, and for the rest what the answer
    said. None unless it is clear."""
    from .claims import (
        _sentence_at, figure_meant, figures_of, is_another_later, may_be_a_loss,
        says_which_kind, subjects_in, topics_in)
    if _names_another(message, value, prior_response):
        return None
    named = subjects_in(message, loose=True)
    others = named - subjects_in(prior_response)
    if others - subjects_in(message):
        return None      # typed without a capital: a name, or any word
    if (others or topics_in(message) - topics_in(prior_response)) and not days_in(message):
        return None      # another figure: the answer's day is not its day
    answers = figures_of(prior_response)
    texts = [message, prior_response]
    if len(answers) == 1:
        texts.insert(1, _sentence_at(prior_response, answers[0][0].start()))
    figure = figure_meant(texts)
    if not figure or figure.day.startswith(ABOUT):
        return None
    # After "€0.30 adjusted for the split", "it was €0.40" is adjusted as well.
    if not says_which_kind(message) and any(
            is_another_later(figure, prior_response, amount)
            for amount in _amounts_said_of(figure, prior_response)):
        return None
    if may_be_a_loss(figure, amount_at(message, value.span(1)), texts[:2]):
        return None      # "actually it was €12 million", after a loss: is that one?
    return _in_the_unit_meant(figure, message, value, prior_response)


def _amounts_said_of(figure: Figure, answer: str) -> list[re.Match]:
    """The amounts in an answer that are given for a figure. A single one is."""
    from .claims import _SENTENCE_END, _sentence_at, topics_in
    amounts = amounts_in(answer)
    if len(amounts) == 1:
        return amounts
    given, end = [], 0
    for amount in amounts:
        sentence = _sentence_at(answer, amount.start())
        # In "Porsche AG share price was ~; Porsche SE share price was ~", what
        # stands before the second amount tells whose it is.
        since = answer[end:amount.start()]
        since = since[max((stop.end() for stop in _SENTENCE_END.finditer(since)), default=0):]
        if (figure.topic, figure.measure) in topics_in(sentence) and _can_be_of(
                figure, since if topics_in(since) else sentence):
            given.append(amount)
        end = amount.end()
    return given


def _can_be_of(figure: Figure, text: str) -> bool:
    """Whether what a text says of a figure can be of the company of this one."""
    from .claims import forms_of, subjects_in
    forms = forms_of(figure.subject, text)
    return figure.subject in (subjects_in(text) or {figure.subject}) and (
        not forms or any(same_company(figure.form, form) for form in forms))


_SCALED = re.compile(rf"\d\s*(?:{SCALE}|[kmb])\b", re.IGNORECASE)
_AS_A_TOTAL = re.compile(r"\b(?:total|overall|altogether|in\s+all)\b", re.IGNORECASE)


def _in_the_unit_meant(
    figure: Figure, message: str, value: re.Match, prior_response: str,
) -> Optional[Figure]:
    """The figure as a total or for one share. "Actually it was €0.20" has the
    unit of the answer. None if that is not clear: "€10,000,000" is no profit
    per share, and "total profit was €0.20" may be one."""
    from .claims import for_one_share, is_per_share, measures_a_share
    if figure.topic == "share_price":
        return figure
    amount = whole_amount(message, value.span(1))
    total = _AS_A_TOTAL.search(message)
    per_share = is_per_share(message, amount)
    if not per_share:
        before = _amounts_said_of(figure, prior_response)
        units = {is_per_share(prior_response, said.span()) for said in before}
        if len(units) > 1:
            return None
        per_share = True in units and not total
        # Two values of one figure are of one size, a total and a share are not.
        other_size = all(
            far_apart(message[slice(*amount)], said[0]) for said in before)
        if before and other_size == (per_share in units):
            return None
    if per_share:
        figure = for_one_share(figure)
    if measures_a_share(figure.measure) and (
            total or _SCALED.search(message[slice(*amount)])):
        return None
    return figure


# ── Data ─────────────────────────────────────────────────────────────

@dataclass
class DetectedCorrection:
    raw_value: str                       # what the regex captured
    normalized_value: str                # whitespace-stripped
    topic_hint: str = ""                 # e.g. "share_price"
    measure: str = ""                    # e.g. "revenue"
    subject: str = ""                    # e.g. "tallink"; "" if unclear
    day: str = ""                        # e.g. "2022-04-14"
    form: str = ""                       # e.g. "group", for "Tallink Grupp"
    form_elsewhere: str = ""             # see FactualClaim
    attributed_date: str = ""
    matched_pattern: str = ""
    suggested_source_phrase: str = ""    # e.g. "Tallinn Stock Exchange"
    suggested_source_url: str = ""       # e.g. "https://nasdaqbaltic.com/"


# ── Capture orchestrator ─────────────────────────────────────────────

class CorrectionCapture:
    """Detect + persist user corrections."""

    def __init__(
        self,
        *,
        belief_adapter: BeliefAdapter,
        source_registry: SourceRegistry,
        narrative_audit_fn=None,         # injected: append_audit
        on_persist=None,                 # optional callback for tests
    ) -> None:
        self._beliefs = belief_adapter
        self._registry = source_registry
        self._audit = narrative_audit_fn
        self._on_persist = on_persist

    # ── Detection ───────────────────────────────────────────────────
    def detect(
        self,
        user_message: str,
        *,
        prior_response: str = "",
    ) -> Optional[DetectedCorrection]:
        if not user_message:
            return None
        source, url = self._extract_source_hint(user_message)
        topic = self._infer_topic(user_message, prior_response)
        date = self._infer_date(user_message) or self._infer_date(prior_response)
        user_message = without_dots_in_names(user_message)
        prior_response = without_dots_in_names(prior_response or "")
        for pattern in _CORRECTION_PATTERNS:
            match = pattern.search(user_message)
            if match and _states_the_value(user_message, match, prior_response):
                figure = _figure_corrected(user_message, match, prior_response)
                written = amount_at(user_message, match.span(1))
                value = _in_the_currency_of(prior_response, written)
                if not value or not _is_sure_and_clear(user_message, match, prior_response):
                    figure = None
                elif figure and _repeats_the_answer(figure, value, prior_response):
                    continue
                return DetectedCorrection(
                    raw_value=match.group(1).strip(),
                    normalized_value=value or written,
                    topic_hint=figure.topic if figure else topic,
                    measure=figure.measure if figure else "",
                    subject=figure.subject if figure else "",
                    day=figure.day if figure else "",
                    form=figure.form if figure else "",
                    form_elsewhere=figure.form_elsewhere if figure else "",
                    attributed_date=date,
                    matched_pattern=pattern.pattern[:60],
                    suggested_source_phrase=source,
                    suggested_source_url=url,
                )
        # Source-only hint without value (e.g. "use Tallinn Stock Exchange")
        if url:
            return DetectedCorrection(
                raw_value="",
                normalized_value="",
                topic_hint=topic,
                attributed_date=date,
                matched_pattern="source_hint_only",
                suggested_source_phrase=source,
                suggested_source_url=url,
            )
        return None

    @staticmethod
    def _infer_topic(user_message: str, prior_response: str) -> str:
        from .claims import _topic_hint_for     # internal reuse
        text = (user_message or "") + " " + (prior_response or "")
        return _topic_hint_for(text)

    @staticmethod
    def _infer_date(text: str) -> str:
        from .claims import date_phrase
        return date_phrase(days_written(text))

    @staticmethod
    def _extract_source_hint(user_message: str) -> tuple:
        for pat in _SOURCE_HINT_PATTERNS:
            m = pat.search(user_message or "")
            if m:
                phrase = m.group(1).strip()
                url = _resolve_source_to_url(phrase)
                if url:
                    return phrase, url
        return "", ""

    # ── Persistence (synchronous, idempotent) ───────────────────────
    def _save(self, claim: FactualClaim, evidence: list, report: dict) -> None:
        """Store a value, and leave a single one for its company and day: the
        newest, under all that is known of the name of the company.

        While "Porsche" is being stored as "Porsche AG", another session,
        perhaps on another server, can store "Porsche SE". So nothing older is
        replaced before a look after storing tells that it still is one company.
        If it is not, what was stored is taken back."""
        from .evidence import topic_key_for, what_is_known
        unclear = _UnclearCompany("there are corrections for several companies of that name")
        known = what_is_known(claim, self._beliefs)
        if known is None:
            raise unclear
        stored = self._beliefs.upsert(
            topic_key_for(replace(claim, form=known.form)),
            claim.normalized_value, evidence, confidence=0.9)
        report["belief_upserted"] = True
        for _look in range(_LOOKS):
            known = what_is_known(claim, self._beliefs)
            if known is None:
                if self._take_back(stored, claim):
                    report["belief_upserted"] = False
                    raise unclear
                return      # a newer one has replaced it, so it was clear then
            of_the_day = [belief for belief in known.beliefs if belief.day == stored.day]
            key = topic_key_for(replace(claim, form=known.form))
            if not of_the_day:
                return      # replaced, or the store cannot be read
            newest, *older = of_the_day
            if newest.topic_key != key:
                self._beliefs.move(newest, key)
                continue
            # Asymmetric confirmation: supersede prior beliefs on same topic
            report["beliefs_superseded"] += self._beliefs.supersede_others(
                key, newest.belief_id, reason="user_correction")
            report["beliefs_superseded"] += sum(
                self._beliefs.retract(belief.belief_id, "user_correction",
                                      replaced_by=newest.belief_id)
                for belief in older if belief.topic_key != key)
            return

    def _take_back(self, stored: GroundedBelief, claim: FactualClaim) -> bool:
        """Withdraw a value. What it had replaced counts again, but only the
        newest under each name. False when it had been replaced itself."""
        if not self._beliefs.take_back(stored.belief_id):
            return False
        for belief in self._beliefs.find_all_of(claim.subject):
            self._beliefs.supersede_others(
                belief.topic_key, belief.belief_id, reason="user_correction")
        return True

    def persist(
        self,
        correction: DetectedCorrection,
        *,
        loop_count: int = 0,
    ) -> dict:
        """Write the correction into the world. Returns a report dict."""
        report: dict = {
            "belief_upserted": False,
            "beliefs_superseded": 0,
            "source_registered": False,
            "audit_appended": False,
        }
        # Source registration first (cheap, useful even if value missing)
        if correction.suggested_source_url and correction.topic_hint:
            try:
                self._registry.register(
                    topic=correction.topic_hint,
                    key="default",
                    url=correction.suggested_source_url,
                    learned_from="user_correction",
                    notes=f"learned from phrase: '{correction.suggested_source_phrase}'",
                )
                report["source_registered"] = True
            except Exception as exc:
                logger.warning("correction.persist: source register failed: %s", exc)

        # Belief upsert if a value was captured and it is clear what it is the
        # value of. Stored otherwise, it would never be found, or be held
        # against another figure.
        refused = "the belief store refused it"
        if correction.normalized_value and not correction.subject:
            refused = ("it is not clear which figure, whose or of which day, "
                       "or whether it is certain")
        elif correction.normalized_value:
            fake_claim = FactualClaim(
                text=correction.normalized_value,
                kind=ClaimKind.NUMERIC_PRICE,
                span=(0, len(correction.normalized_value)),
                normalized_value=correction.normalized_value,
                attributed_date=correction.attributed_date,
                topic_hint=correction.topic_hint,
                measure=correction.measure,
                subject=correction.subject,
                day=correction.day,
                form=correction.form,
                form_elsewhere=correction.form_elsewhere,
            )
            try:
                self._save(fake_claim, [{
                    "source": "user_correction",
                    "phrase": correction.suggested_source_phrase or "",
                    "url": correction.suggested_source_url or "",
                }], report)
            except _UnclearCompany as exc:
                refused = str(exc)
            except Exception as exc:
                logger.warning("correction.persist: belief upsert failed: %s", exc)

        saved = report["belief_upserted"] or not correction.normalized_value

        # Narrative audit — immutable record of the correction event.
        # Wrap defensively; audit-log I/O failures (e.g. read-only fs in
        # tests) must never break correction capture.
        if self._audit:
            try:
                self._audit(
                    finding=(
                        f"User correction captured: topic={correction.topic_hint or '(unknown)'}"
                        f" value={correction.normalized_value or '(no value)'}"
                        f" source={correction.suggested_source_url or '(none)'}"
                        + ("" if saved else f" NOT SAVED: {refused}")
                    ),
                    loop_count=loop_count,
                    sources=["correction_capture"],
                    severity="info" if saved else "warn",
                )
                report["audit_appended"] = True
            except Exception as exc:
                logger.debug("correction.persist: audit append swallowed: %s", exc)

        if self._on_persist:
            try:
                self._on_persist(correction, report)
            except Exception:
                pass

        # Transfer-memory hook (Phase 17). Fires only when something was
        # actually upserted so the nightly compiler has a real source row
        # to refer to. Failures are swallowed — correction capture must
        # never break because the transfer-memory subsystem is unavailable.
        if report.get("belief_upserted") or report.get("source_registered"):
            try:
                _queue_grounding_transfer_event(correction)
            except Exception:
                logger.debug(
                    "correction.persist: transfer_memory hook failed",
                    exc_info=True,
                )

        return report

    def detect_and_persist(
        self,
        user_message: str,
        *,
        prior_response: str = "",
        loop_count: int = 0,
    ) -> Optional[DetectedCorrection]:
        c = self.detect(user_message, prior_response=prior_response)
        if c is None:
            return None
        self.persist(c, loop_count=loop_count)
        return c


# ── Transfer-memory hook ─────────────────────────────────────────────

def _queue_grounding_transfer_event(correction: "DetectedCorrection") -> None:
    """Append a transfer-memory event for the nightly compiler.

    Crucially, the corrected numeric value is NOT included in the payload
    — the lesson we want to compile is the verification discipline (use
    authoritative sources for date-sensitive numeric claims), not the
    specific value (which belongs in the belief-store).
    """
    import hashlib
    from app.transfer_memory import append_event, TransferKind

    src_key = (
        correction.topic_hint
        or correction.suggested_source_phrase
        or correction.matched_pattern
        or "grounding"
    )
    h = hashlib.sha256(src_key.encode()).hexdigest()[:16]
    source_id = f"grounding_{h}"
    summary = (
        f"correction on topic={correction.topic_hint or 'unknown'}"
        + (
            f" via {correction.suggested_source_phrase}"
            if correction.suggested_source_phrase else ""
        )
    )[:240]
    append_event(
        kind=TransferKind.GROUNDING_CORRECTION,
        source_id=source_id,
        summary=summary,
        payload={
            "topic_hint": correction.topic_hint,
            "suggested_source_phrase": correction.suggested_source_phrase,
            "attributed_date": correction.attributed_date,
            "matched_pattern": correction.matched_pattern,
            # Deliberately omitting normalized_value / suggested_source_url
            # — those are facts that belong in the belief-store, not in
            # cross-domain procedural memory.
        },
    )
