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
    AMOUNT, DOT_IN_A_SENTENCE, HARMLESS, IS, SAID_BY, SOURCE, SOURCE_URLS, SUBJECT, ClaimKind,
    FactualClaim, Figure, Said, date_phrase, figure_said, figures_of, is_one_company,
    sentences_of, without_marks, _DAY, _NAME, _NO_NAME, _topic_hint_for)
from .notation import (
    CODES, MINUS, SCALE, amount_at, amounts_in, currency_of, days_in, days_written, far_apart,
    is_negative, is_same_number, split_days, today, whole_amount)
from .notation import AMOUNT as _ANY_NUMBER
from .rewriter import NOT_SAVED, asks_for_all, figure_in, without_notices
from .source_registry import SourceRegistry

logger = logging.getLogger(__name__)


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
        # Long enough for the sentence that `persist` asks for.
        r"\b(?:actually|in\s+fact|no,?|nope|wrong)\b[^.\n]{0,160}?"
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


def _resolve_source_to_url(name: str) -> Optional[str]:
    norm = re.sub(r"\s+homepage$|\s+website$|\s+page$|\s+site$",
                  "", name.strip().lower())
    if norm in SOURCE_URLS:
        return SOURCE_URLS[norm]
    # Partial match
    for key, url in SOURCE_URLS.items():
        if key in norm or norm in key:
            return url
    return None


# ── What is corrected ────────────────────────────────────────────────

# Between "no" or "actually" and the value a correction only says that this is
# the value. "I have no more than €500" and "it's not €0.65" say other things.
_LINKING_WORDS = frozenset(
    "actually in fact no nope wrong really sorry i see think know believe it"
    " that this the a s is was were be should on of de for at as about around only exactly"
    " just price value amount figure number cost correct actual right real share stock"
    " closing net gross operating adjusted average market cap valuation revenue earnings eps"
    " profit ebitda gdp per annual quarterly total".split()
)

# "No, you mixed up the years, it was €0.595": whatever is said before it.
_SO_IT_IS = re.compile(
    r"[,;:–]\s*(?:it|that|this)(?:['’]?s|\s+(?:is|was|should\s+be))\s*$", re.IGNORECASE)


def _states_the_value(message: str, match: re.Match, prior_response: str) -> bool:
    """Whether the user says what a value is. Of what, `_read_correction` tells."""
    value = whole_amount(message, match.span(1))
    said = {word.lower() for word in re.findall(r"[^\W\d_]+", prior_response) if word[0].isupper()}
    between = split_days(message[match.start():value[0]])[1]
    if message[value[1]:].lstrip().startswith("?"):
        return False
    return bool(_SO_IT_IS.search(between)) or all(
        word.lower() in _LINKING_WORDS | said
        or word[0].isupper() and not re.fullmatch(_NO_NAME, word, re.IGNORECASE)
        for word in re.findall(r"[^\W\d_]+", between))


# What a correction may look like, in the form of claims.sentences_of.
_NOT_SO = (r"(?i:no|nope|wrong|sorry|actually|in\ fact|(?:that|it)(?:['’]s|\ is|\ was)\ "
           r"(?:wrong|not\ (?:right|correct|true))|you(?:['’]re|\ are|\ were)\ wrong"
           r"(?:\ (?:about|on)\ (?:that|this|it))?|i\ (?:see|know)(?:\ that)?)")
_OPENING = rf"(?:{_NOT_SO}(?:[,:;!]|\ [-–])?\ )"
_CORRECTION = re.compile(
    rf"{_OPENING}*(?:{_DAY},?\ )?(?:{SUBJECT}(?:{IS}|(?i:\ should\ be))\ (?:(?i:actually|really)\ )?)?"
    rf"{AMOUNT}(?:\ (?i:for|of)\ (?P<for_whom>{_NAME}))?(?:,?\ {_DAY})?"
    rf"(?:,?\ (?i:not|instead\ of|rather\ than)\ \#)?(?:,?\ {SAID_BY})?[.!]?", re.VERBOSE)
_BEFORE_IT = re.compile(rf"{_OPENING}*{_NOT_SO}[.!]?|{HARMLESS.pattern}", re.VERBOSE)
_AFTER_IT = re.compile(
    rf"""{HARMLESS.pattern}
    | (?i:(?:please\ )?(?:remember|note|save|correct|fix|update)\ (?:it|that|this))[.!]?
    | (?i:you\ can\ (?:get|find|check|see)\ (?:it|this|that)|use|check|see)(?i:\ (?:from|on|at))?
      (?i:\ the)?\ {SOURCE}(?i:\ (?:from\ now\ on|next\ time))?[.!]?
    """, re.VERBOSE)


def _read_correction(message: str) -> Optional[tuple[Said, re.Match]]:
    """What a message says, and the amount that it gives. None unless it is one
    plain correction, and all else in it clearly says nothing about the value."""
    found = None
    for sentence in sentences_of(message):
        if (_AFTER_IT if found else _BEFORE_IT).fullmatch(sentence.outline):
            continue
        match = _CORRECTION.fullmatch(sentence.outline)
        said = figure_said(match, sentence.days) if match else None
        if found or said is None:
            return None
        value, *wrong = sentence.amounts
        if any(is_same_number(value[0], amount[0]) for amount in wrong):
            return None         # "it was €0.60, not €0.60"
        found = said, value
    return found


def _figures_before(prior_response: str) -> Optional[list[tuple[str, Figure]]]:
    """The figures that an answer gives or asks about, each with its amount. None
    if one of them is not clear."""
    asked = figure_in(prior_response)
    given = [asked] if asked else [
        (amount[0], figure) for amount, figure in figures_of(prior_response)]
    return given if all(
        figure and figure.is_sure and figure.is_complete for _, figure in given) else None


def _figure_corrected(message: str, prior_response: str) -> Optional[Figure]:
    """Which figure the user corrects: what they say, and for the rest what the
    answer said. None unless it is clear."""
    read = _read_correction(message)
    # They were asked to write all of it in one sentence, so that is what counts.
    before = [] if asks_for_all(prior_response) else _figures_before(without_notices(prior_response))
    if read is None or before is None:
        return None
    (figure, is_now, per_share), value = read
    fits = [one for one in before if figure.can_be(one[1])]
    if len(fits) > 1:
        fits = [one for one in fits if one[1].day == figure.day]
    if not is_one_company(one.form for _, one in fits):
        return None         # "Porsche", after an answer about the AG and the SE
    if len(fits) == 1:
        given, other = fits[0]
        # "Tallink's share price is €0.595", after one of 2022. And two values of
        # one figure are of one size and sign: "€12" can be meant as "€12 million",
        # and "€12 million" as a loss after "-€10 million".
        if (per_share and not other.is_per_share
                or figure.subject and is_now and not figure.day and other.day != today().isoformat()
                or given and (far_apart(value[0], given)
                              or is_negative(given) and not is_negative(value[0]))):
            return None
        figure = figure.completed(other)
    elif is_now and not figure.day and not days_in(prior_response):
        figure = replace(figure, day=today().isoformat())
    # "The share price", after an answer about the adjusted one.
    is_vague = any(
        (other.subject, other.topic) == (figure.subject, figure.topic)
        and set(figure.measure.split("_")) - {""} < set(other.measure.split("_")) - {""}
        for _, other in before)
    return figure if figure.is_complete and not is_vague else None


def _with_currency(message: str, prior_response: str) -> str:
    """The message with the currency of the answer, if it gives a bare number."""
    currencies = {currency_of(said[0]) for said in amounts_in(prior_response)}
    numbers = list(_ANY_NUMBER.finditer(split_days(message)[1]))
    if amounts_in(message) or len(numbers) != 1 or len(currencies) != 1:
        return message
    end = numbers[0].end()
    return f"{message[:end]} {currencies.pop()}{message[end:]}"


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
    attributed_date: str = ""
    matched_pattern: str = ""
    suggested_source_phrase: str = ""    # e.g. "Tallinn Stock Exchange"
    suggested_source_url: str = ""       # e.g. "https://nasdaqbaltic.com/"
    is_repeated: bool = False            # True after a reply that says "Not saved"
    not_saved: str = ""                  # why the value was not saved, for the user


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
        reply = without_marks(prior_response or "")
        prior_response = without_notices(reply)
        user_message = _with_currency(without_marks(user_message), prior_response)
        topic = _topic_hint_for(f"{user_message} {prior_response}")
        date = self._infer_date(user_message) or self._infer_date(prior_response)
        # The patterns stop at a dot, and "Acme Corp. share price" has one.
        searched = DOT_IN_A_SENTENCE.sub(" ", user_message)
        for pattern in _CORRECTION_PATTERNS:
            match = pattern.search(searched)
            if match and _states_the_value(user_message, match, prior_response):
                figure = _figure_corrected(user_message, reply) or Figure(topic=topic)
                return DetectedCorrection(
                    raw_value=match.group(1).strip(),
                    normalized_value=amount_at(user_message, match.span(1)),
                    topic_hint=figure.topic,
                    measure=figure.measure,
                    subject=figure.subject,
                    day=figure.day,
                    form=figure.form,
                    attributed_date=date,
                    matched_pattern=pattern.pattern[:60],
                    suggested_source_phrase=source,
                    suggested_source_url=url,
                    is_repeated=reply.startswith(NOT_SAVED),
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
    def _infer_date(text: str) -> str:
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
        """Store a value in place of the one that is known for its company and
        day, under all that is known of the name of the company."""
        from .evidence import day_of, topic_key_for, what_is_known

        def choose(of_that_name: list[GroundedBelief]) -> tuple[str, list[str]]:
            known = what_is_known(claim, of_that_name)
            if known is None:
                raise _UnclearCompany("there are corrections for several companies of that name")
            key = topic_key_for(replace(claim, form=known.form))
            return key, [belief.belief_id for belief in known.beliefs
                         if belief.day == day_of(claim)]

        # Asymmetric confirmation: supersede prior beliefs on same topic
        report["beliefs_superseded"] = self._beliefs.replace(
            claim.subject, choose, claim.normalized_value, evidence, confidence=0.9)
        report["belief_upserted"] = True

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
        in_one_sentence = (
            "in one sentence with the company, the exact figure and the day or period, such as "
            f"“Actually, the share price of <company> on <day> was {correction.normalized_value}.”")
        refused, tell = "the belief store refused it", (
            f"storing it failed. Please tell me again later, {in_one_sentence}")
        if correction.normalized_value and not correction.subject:
            refused = ("it is not clear which figure, whose or of which day, "
                       "or whether it is certain")
            tell = f"I can't tell for certain which figure it is. Please write it {in_one_sentence}"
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
            )
            try:
                self._save(fake_claim, [{
                    "source": "user_correction",
                    "phrase": correction.suggested_source_phrase or "",
                    "url": correction.suggested_source_url or "",
                }], report)
            except _UnclearCompany as exc:
                refused = str(exc)
                tell = ("I have verified figures for several companies of that name. "
                        "Please write it in one sentence with the full name, such as “Acme AG”, "
                        "the exact figure and the day or period.")
            except Exception as exc:
                logger.warning("correction.persist: belief upsert failed: %s", exc)

        saved = report["belief_upserted"] or not correction.normalized_value
        # Without a topic it is no figure that is kept here: "No, it was €80".
        is_kept_here = correction.topic_hint or correction.is_repeated
        correction.not_saved = tell if is_kept_here and not saved else ""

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
