"""Pure response transformer: draft + EvidenceCheck → final text.

Three rewrite paths, one per aggregate decision:

  ALLOW    → draft passes through unchanged
  ESCALATE → draft replaced with an honest "I need to fetch this" message
             that names the registered source if one exists
  BLOCK    → draft replaced with a refusal that cites the contradicting
             belief value and source

The rewriter NEVER sends invented data; it only transforms text the
caller already produced or replaces it with templates whose content
is derived strictly from the EvidenceCheck.
"""
from __future__ import annotations

import re
from calendar import month_name
from dataclasses import dataclass
from typing import Optional

from .belief_adapter import GroundedBelief
from .claims import FactualClaim, Figure, named_figure
from .evidence import EvidenceCheck, GroundingDecision, GroundingVerdict


@dataclass
class RewriterResult:
    text: str
    decision: GroundingDecision
    explanation: str       # short human-readable note for logging


def rewrite_response(draft: str, check: EvidenceCheck) -> RewriterResult:
    if not check.verdicts:
        # No high-stakes claims → no rewrite needed
        return RewriterResult(
            text=draft,
            decision=GroundingDecision.ALLOW,
            explanation="no factual claims detected",
        )

    if check.aggregate_decision == GroundingDecision.ALLOW:
        return RewriterResult(
            text=draft,
            decision=GroundingDecision.ALLOW,
            explanation="all claims backed by verified beliefs",
        )

    if check.aggregate_decision == GroundingDecision.BLOCK:
        return RewriterResult(
            text=_render_block(check),
            decision=GroundingDecision.BLOCK,
            explanation=_first_blocked(check).reason if _first_blocked(check) else "blocked",
        )

    # ESCALATE
    return RewriterResult(
        text=_render_escalate(check),
        decision=GroundingDecision.ESCALATE,
        explanation=_first_escalated(check).reason if _first_escalated(check) else "escalated",
    )


# ── Renderers ────────────────────────────────────────────────────────

def _first_blocked(check: EvidenceCheck) -> Optional[GroundingVerdict]:
    return next(
        (v for v in check.verdicts if v.decision == GroundingDecision.BLOCK),
        None,
    )


def _first_escalated(check: EvidenceCheck) -> Optional[GroundingVerdict]:
    return next(
        (v for v in check.verdicts if v.decision == GroundingDecision.ESCALATE),
        None,
    )


def _render_block(check: EvidenceCheck) -> str:
    v = _first_blocked(check)
    if v is not None and v.backing_belief is not None:
        return _render_unclear(v, v.backing_belief)
    if v is None or v.contradicted_belief is None:
        return (
            "I started to give an answer, but it conflicts with a verified "
            "belief I already hold. Refusing to send the inconsistent text."
        )
    # Say which date the value is for: the draft may be about another one.
    cb = v.contradicted_belief
    return (
        f"I started to say {v.claim.normalized_value}, but I have a verified "
        f"figure for {_named(v.claim, cb.day)}: {cb.value}{_source_of(cb)}. "
        "I'll trust the verified belief over the draft and not send the "
        "inconsistent figure."
    )


def _render_unclear(v: GroundingVerdict, belief: GroundedBelief) -> str:
    return (
        f"My draft said {v.claim.normalized_value}, and I can't tell for certain "
        f"which figure that is. What I have verified is {_named(v.claim, belief.day)}: "
        f"{belief.value}{_source_of(belief)}. Which figure do you mean?"
    )


def _source_of(belief: GroundedBelief) -> str:
    sources = ", ".join(
        s.get("url") or s.get("source") or str(s)
        for s in (belief.evidence_sources or [])
        if s
    )[:200]
    return f" (source: {sources})" if sources else ""


def _named(claim: FactualClaim, day: str) -> str:
    """The figure in words: "Tallink's net profit for Q3 2024". `figure_in` reads
    it back."""
    # As it is written, and with capitals if the user wrote none.
    whose = " ".join(word if word != word.lower() or word in ("of", "the", "de") else word.capitalize()
                     for word in claim.called.split())
    price = "share price" if claim.topic_hint == "share_price" else ""
    words = f"{claim.measure.replace('_', ' ')} {price}".strip()
    when = f" for {_day_in_words(day)}" if day else ""
    return f"{whose}{chr(39) if whose.endswith('s') else chr(39) + 's'} {words}{when}"


def _day_in_words(day: str) -> str:
    """"Q3 2024" for "2024-q3", "March 2024" for "2024-03"."""
    part = re.fullmatch(r"(\d{4})-(?:([qh]\d)|(0[1-9]|1[0-2]))", day)
    if not part:
        return day
    return f"{part[2].upper() if part[2] else month_name[int(part[3])]} {part[1]}"


# What a figure is called in the two replies that say for certain which one is
# meant. The user answers them: "actually it was €12 million".
_REPLY_ABOUT = re.compile(
    r"I (?:don't|started to say [^\n]{1,80}?, but I) have a verified figure for "
    r"(?P<figure>[^\n]{1,200}?)(?: yet\. I|: (?P<value>[^\n]{1,200}?)(?: \(source: |\. I))")


def figure_in(reply: str) -> Optional[tuple[str, Figure]]:
    """The figure that one of the replies of this module is about, and the value
    that is known for it, if any."""
    about = _REPLY_ABOUT.match(reply)
    figure = named_figure(about["figure"]) if about else None
    return (about["value"] or "", figure) if about and figure else None


def _render_escalate(check: EvidenceCheck) -> str:
    v = _first_escalated(check)
    if v is None:
        return (
            "I drafted a factual answer but don't have verified evidence "
            "for it. I'd rather fetch the data first than send something "
            "I'm not sure about — would you like me to look it up?"
        )
    if v.backing_belief is not None and v.backing_belief.is_verified() and not v.claim.is_sure:
        return _render_unclear(v, v.backing_belief)
    is_clear = v.claim.is_sure and v.claim.called
    topic_phrase = (_named(v.claim, v.claim.day) if is_clear
                    else v.claim.topic_hint.replace("_", " ") or "this fact")
    which = ("" if is_clear or not v.claim.topic_hint
             else " If so, for which company and day do you mean it?")
    if v.is_unchecked:
        return (
            f"I can't read my verified figures at the moment, so I can't check my "
            f"answer about {topic_phrase}. Do you want me to look it up from an "
            f"authoritative source instead?{which}"
        )
    # Not "I don't have it": there may be a verified figure, and it was not found.
    known = (f"I don't have a verified figure for {topic_phrase} yet" if is_clear
             else f"I can't match my draft to a verified figure for {topic_phrase}")
    if v.suggested_source:
        return (
            f"{known}. I can "
            f"fetch it from {v.suggested_source} before answering — would "
            f"you like me to do that?{which}"
        )
    return (
        f"{known}. I'd rather "
        "look it up from an authoritative source than guess. Do you want me "
        "to fetch it, or do you have a source you'd like me to use?" + which
    )


# ── Notices ──────────────────────────────────────────────────────────
#
# They stand before the reply: a long one is cut at its end.

def not_checked_notice() -> str:
    """For an answer that goes out although the check of its figures failed."""
    return ("Not checked: I couldn't compare the figures in this answer with what "
            "I have verified.\n\n")


NOT_SAVED = "Not saved: "


def not_saved_notice(value: str, reason: str) -> str:
    """For the reply to a correction that was not saved."""
    return f"{NOT_SAVED}I haven't saved your correction ({value}), because {reason}\n\n"


_NOTICES = re.compile(r"(?:Not (?:saved|checked): [^\n]+\n\n)+")


def asks_for_all(reply: str) -> bool:
    """Whether a reply asks the user to write a correction as a whole sentence."""
    return bool(re.match(r"Not saved: [^\n]+ Please write it ", reply))


def without_notices(reply: str) -> str:
    """The reply as it was before a notice was added."""
    return _NOTICES.sub("", reply, count=1) if _NOTICES.match(reply) else reply
