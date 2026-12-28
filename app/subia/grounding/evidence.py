"""Per-claim evidence checking → ALLOW / ESCALATE / BLOCK decision.

This is the deterministic core of the grounding gate. Pure functions
over (claim, belief, source registry) so the policy is auditable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Optional

from .belief_adapter import BeliefAdapter, GroundedBelief
from .claims import FactualClaim, is_one_company, same_company
from .notation import ABOUT, days_in, same_amount
from .source_registry import SourceRegistry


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


def topic_key_for(claim: FactualClaim) -> str:
    """Build a canonical lookup key for the belief store.

    Format: ``{topic}.{measure}@{subject}::{day}``, e.g.
    ``share_price@tallink::2022-04-14``. Parts that are not known are left
    out. Falls back to ``general_fact::<hash-of-text>`` if no topic hint.
    However the day is written, the same day gives the same key.
    """
    if claim.topic_hint:
        day = claim.day or min(days_in(claim.attributed_date), default="")
        about = _about(claim)
        return f"{about}::{day}" if day else about
    import hashlib
    h = hashlib.sha256(claim.text.encode("utf-8")).hexdigest()[:12]
    return f"general_fact::{h}"


def _about(claim: FactualClaim) -> str:
    """The key without its day: which figure, and whose."""
    about = claim.topic_hint
    if claim.measure:
        about += f".{claim.measure}"
    if claim.subject:
        about += f"@{claim.subject}"
    return about


def _about_company(form: str, beliefs: list[GroundedBelief]) -> list[GroundedBelief]:
    """Those about the company of this form. None when it can be several:
    "Porsche" when there is a price of "Porsche AG" and one of "Porsche SE"."""
    found = [belief for belief in beliefs if same_company(form, belief.form)]
    return found if is_one_company(belief.form for belief in found) else []


def _belief_for(
    claim: FactualClaim, belief_adapter: BeliefAdapter,
) -> Optional[GroundedBelief]:
    """Find the belief about the same figure of the same subject and day.

    When it is not clear what a claim is about, no belief can confirm or
    contradict it: one company's price would be held against another's.
    """
    if not (claim.topic_hint and claim.subject):
        return None
    if not claim.day.startswith(ABOUT):
        return next(iter(_about_company(
            claim.form, belief_adapter.find_all(topic_key_for(claim)))), None)
    # "4 years ago": the belief of the nearest day, if there is one near it.
    meant = date.fromisoformat(claim.day.removeprefix(ABOUT))

    def distance(belief: GroundedBelief) -> int:
        try:
            day = date.fromisoformat(belief.topic_key.partition("::")[2])
        except ValueError:
            return _NEAR_DAYS + 1     # about a longer time, or no day at all
        return abs((day - meant).days)

    near = [belief for belief in belief_adapter.find_all_days(_about(claim))
            if distance(belief) <= _NEAR_DAYS]
    return min(_about_company(claim.form, near), key=distance, default=None)


def decide_for_claim(
    claim: FactualClaim,
    *,
    belief_adapter: BeliefAdapter,
    source_registry: SourceRegistry,
) -> GroundingVerdict:
    """Single-claim decision. Pure-ish (reads adapters, no writes)."""
    belief = _belief_for(claim, belief_adapter)

    # Case 1: verified belief AGREES with the claim → ALLOW
    same = same_amount(claim.normalized_value, belief.value) if belief else None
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
