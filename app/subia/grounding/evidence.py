"""Per-claim evidence checking → ALLOW / ESCALATE / BLOCK decision.

This is the deterministic core of the grounding gate. Pure functions
over (claim, belief, source registry) so the policy is auditable.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import NamedTuple, Optional

from .belief_adapter import BeliefAdapter, GroundedBelief
from .claims import FactualClaim, full_form, is_one_company, same_company
from .notation import ABOUT, days_in, same_amount
from .source_registry import SourceRegistry

logger = logging.getLogger(__name__)


# How far from "N years ago" a stored day may be.
_NEAR_DAYS = 31


class GroundingDecision(str, Enum):
    ALLOW    = "allow"     # backed by a verified belief
    ESCALATE = "escalate"  # would-be claim — fetch first, then answer
    BLOCK    = "block"     # claim contradicts a verified belief — refuse


@dataclass
class GroundingVerdict:
    claim: FactualClaim
    decision: GroundingDecision
    reason: str
    backing_belief: Optional[GroundedBelief] = None
    suggested_source: str = ""           # URL from registry, if any
    contradicted_belief: Optional[GroundedBelief] = None
    may_contradict: bool = False         # the backing belief, if it is that figure
    is_unchecked: bool = False           # True when the beliefs could not be read


def topic_key_for(claim: FactualClaim) -> str:
    """Build a canonical lookup key for the belief store.

    Format: ``{topic}.{measure}@{subject}::{day}::{form}``, e.g.
    ``share_price@tallink::2022-04-14``. Parts that are not known are left
    out. Falls back to ``general_fact::<hash-of-text>`` if no topic hint.
    However the day is written, the same day gives the same key.

    There are no beliefs under older keys: before these, saving a correction
    called a method that the belief store did not have, so none was ever kept.
    """
    if claim.topic_hint:
        day = day_of(claim)
        parts = [_about(claim), *([day, claim.form] if day else [])]
        return "::".join(part for part in parts if part)
    import hashlib
    h = hashlib.sha256(claim.text.encode("utf-8")).hexdigest()[:12]
    return f"general_fact::{h}"


def day_of(claim: FactualClaim) -> str:
    return claim.day or min(days_in(claim.attributed_date), default="")


def _about(claim: FactualClaim) -> str:
    """The key without its day and form: which figure, and whose."""
    about = claim.topic_hint
    if claim.measure:
        about += f".{claim.measure}"
    if claim.subject:
        about += f"@{claim.subject}"
    return about


class Known(NamedTuple):
    """What is known about one figure of one company."""
    beliefs: list[GroundedBelief]    # of any day, newest first
    form: str                        # the full one of the company: "group_as"


def what_is_known(claim: FactualClaim, of_that_name: list[GroundedBelief]) -> Optional[Known]:
    """The beliefs about this figure of this company, among those about every
    company of that name. None if the claim can be about several of them.

    Most companies are called with and without "Group" or "AG". But once there
    are beliefs about "Porsche AG" and "Porsche SE", whichever figures they are
    about, "Porsche" can be either, and what is stored about it is left out for
    both.
    """
    forms = {belief.form for belief in of_that_name}
    others = [form for form in forms if not same_company(claim.form, form)]
    said = set(claim.form.split("_"))
    its_forms = [form for form in forms if form not in others and (
        # "Acme Co. Ltd." is "Acme Ltd.", also when there is an "Acme Co. Inc."
        said <= set(form.split("_")) or not any(same_company(form, other) for other in others))]
    if not is_one_company(its_forms):
        return None
    return Known(
        [belief for belief in of_that_name
         if belief.about == _about(claim) and belief.form in its_forms],
        full_form([claim.form, *its_forms]))


def _belief_for(
    claim: FactualClaim, belief_adapter: BeliefAdapter,
) -> Optional[GroundedBelief]:
    """Find the belief about the same figure of the same subject and day.

    When it is not clear what a claim is about, no belief can confirm or
    contradict it: one company's price would be held against another's.
    """
    if not (claim.topic_hint and claim.subject):
        return None
    known = what_is_known(claim, belief_adapter.find_all_of(claim.subject))
    beliefs = known.beliefs if known else []
    if not claim.day.startswith(ABOUT):
        return next((belief for belief in beliefs if belief.day == day_of(claim)), None)
    # "4 years ago": the belief of the nearest day, if there is one near it.
    meant = date.fromisoformat(claim.day.removeprefix(ABOUT))

    def distance(belief: GroundedBelief) -> int:
        try:
            day = date.fromisoformat(belief.day)
        except ValueError:
            return _NEAR_DAYS + 1     # about a longer time, or no day at all
        return abs((day - meant).days)

    nearest = min(beliefs, key=distance, default=None)
    return nearest if nearest and distance(nearest) <= _NEAR_DAYS else None


def decide_for_claim(
    claim: FactualClaim,
    *,
    belief_adapter: BeliefAdapter,
    source_registry: SourceRegistry,
) -> GroundingVerdict:
    """Single-claim decision. Pure-ish (reads adapters, no writes)."""
    try:
        belief = _belief_for(claim, belief_adapter)
    except Exception:
        logger.warning("grounding: belief lookup failed", exc_info=True)
        return GroundingVerdict(
            claim=claim,
            decision=GroundingDecision.ESCALATE,
            reason="the beliefs could not be read",
            suggested_source=_suggest_source(claim, source_registry),
            is_unchecked=True,
        )

    same = same_amount(claim.normalized_value, belief.value) if belief else None
    # Not a plain sentence: it may be the figure of the belief, or another one.
    # Neither confirmed nor called wrong → ESCALATE.
    if belief and not claim.is_sure:
        return GroundingVerdict(
            claim=claim,
            decision=GroundingDecision.ESCALATE,
            reason="it is not clear that the belief is about this figure",
            backing_belief=belief,
            suggested_source=_suggest_source(claim, source_registry),
            may_contradict=belief.is_verified() and same is False,
        )

    # Case 1: verified belief AGREES with the claim → ALLOW
    if belief and belief.is_verified() and same is not None:
        if same:
            return GroundingVerdict(
                claim=claim,
                decision=GroundingDecision.ALLOW,
                reason="claim matches a verified belief",
                backing_belief=belief,
            )
        # Case 2: verified belief CONTRADICTS the claim → BLOCK
        return GroundingVerdict(
            claim=claim,
            decision=GroundingDecision.BLOCK,
            reason=(
                f"claim ({claim.normalized_value}) contradicts a verified "
                f"belief ({belief.value})"
            ),
            contradicted_belief=belief,
        )

    # Case 3: belief exists but unverified, or not comparable → ESCALATE
    if belief is not None:
        return GroundingVerdict(
            claim=claim,
            decision=GroundingDecision.ESCALATE,
            reason="belief exists but lacks evidence sources"
                   if same is not None else "belief is not comparable",
            backing_belief=belief,
            suggested_source=_suggest_source(claim, source_registry),
        )

    # Case 4: no belief at all → ESCALATE (must fetch)
    return GroundingVerdict(
        claim=claim,
        decision=GroundingDecision.ESCALATE,
        reason="no verified belief backs this claim",
        suggested_source=_suggest_source(claim, source_registry),
    )


def _suggest_source(claim: FactualClaim, registry: SourceRegistry) -> str:
    if not claim.topic_hint:
        return ""
    rs = registry.get(claim.topic_hint)
    return rs.url if rs else ""


@dataclass
class EvidenceCheck:
    """Result of running decide_for_claim over every claim in a draft."""
    verdicts: list = field(default_factory=list)

    @property
    def any_blocked(self) -> bool:
        return any(v.decision == GroundingDecision.BLOCK for v in self.verdicts)

    @property
    def any_escalated(self) -> bool:
        return any(v.decision == GroundingDecision.ESCALATE for v in self.verdicts)

    @property
    def all_allowed(self) -> bool:
        return bool(self.verdicts) and all(
            v.decision == GroundingDecision.ALLOW for v in self.verdicts
        )

    @property
    def aggregate_decision(self) -> GroundingDecision:
        if self.any_blocked:
            return GroundingDecision.BLOCK
        if self.any_escalated:
            return GroundingDecision.ESCALATE
        return GroundingDecision.ALLOW
