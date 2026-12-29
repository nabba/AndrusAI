"""BeliefAdapter — interface that the grounding pipeline talks to.

In production, this delegates to the existing Phase 2 BeliefStore
(`app/subia/belief/store.py`). In tests, the InMemoryBeliefAdapter
provides a clean stub. Decoupling like this lets the grounding
pipeline be unit-tested without ChromaDB / pgvector.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)


@dataclass
class GroundedBelief:
    """Lightweight projection of a Phase 2 Belief, exposed to grounding."""
    belief_id: str
    topic_key: str                      # canonical key, e.g. "share_price@tallink::2022-04-14"
                                        # or "share_price@porsche::2022-04-14::ag"
    value: str                          # normalized value, e.g. "0.595 EUR"
    evidence_sources: list = field(default_factory=list)
    confidence: float = 0.5
    status: str = "ACTIVE"              # mirrors Belief.belief_status
    formed_at: str = ""

    @property
    def about(self) -> str:
        """Which figure, and whose: "share_price@porsche"."""
        return self.topic_key.partition("::")[0]

    @property
    def day(self) -> str:
        """Of which day it is, or ""."""
        return [*self.topic_key.split("::"), ""][1]

    @property
    def form(self) -> str:
        """Which company of that name, e.g. "ag". "" when that was not said."""
        return [*self.topic_key.split("::"), "", ""][2]

    def is_verified(self, *, min_confidence: float = 0.5) -> bool:
        return (
            self.status == "ACTIVE"
            and self.confidence >= min_confidence
            and bool(self.evidence_sources)
        )


class BeliefAdapter(Protocol):
    def find(self, topic_key: str) -> Optional[GroundedBelief]: ...
    def find_all_of(self, subject: str) -> list[GroundedBelief]:
        """The active beliefs about every figure of a company, of any day,
        newest first."""
        ...

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
        formed_at: str = "",
    ) -> GroundedBelief:
        """Save a belief, formed now or at the time given."""
        ...
    def retract(self, belief_id: str, reason: str, *, replaced_by: str = "") -> bool: ...
    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int: ...


# ─────────────────────────────────────────────────────────────────────
# In-memory adapter (tests + offline fallback)
# ─────────────────────────────────────────────────────────────────────

class InMemoryBeliefAdapter:
    """Test-grade adapter. Keeps beliefs in a dict by topic_key."""

    def __init__(self) -> None:
        self._by_id: dict[str, GroundedBelief] = {}
        self._by_key: dict[str, list[str]] = {}    # topic_key → [belief_id]

    def find(self, topic_key: str) -> Optional[GroundedBelief]:
        for bid in self._by_key.get(topic_key, []):
            b = self._by_id.get(bid)
            if b and b.status == "ACTIVE":
                return b
        return None

    def find_all_of(self, subject: str) -> list[GroundedBelief]:
        return sorted(
            (b for b in self._by_id.values() if b.status == "ACTIVE"
             and b.about.partition("@")[2] == subject),
            key=self._age, reverse=True,
        )

    @staticmethod
    def _age(belief: GroundedBelief) -> tuple[str, str]:
        return belief.formed_at, belief.belief_id

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
        formed_at: str = "",
    ) -> GroundedBelief:
        import uuid
        bid = str(uuid.uuid4())
        b = GroundedBelief(
            belief_id=bid,
            topic_key=topic_key,
            value=value,
            evidence_sources=list(evidence_sources),
            confidence=confidence,
            status="ACTIVE",
            formed_at=formed_at or datetime.now(timezone.utc).isoformat(),
        )
        self._by_id[bid] = b
        self._by_key.setdefault(topic_key, []).append(bid)
        return b

    def retract(self, belief_id: str, reason: str, *, replaced_by: str = "") -> bool:
        b = self._by_id.get(belief_id)
        if not b:
            return False
        b.status = "RETRACTED"
        return True

    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int:
        """Mark all beliefs under this key but the newest as replaced."""
        active = sorted((b for bid in self._by_key.get(topic_key, [])
                         if (b := self._by_id[bid]).status == "ACTIVE"), key=self._age)
        for older in active[:-1]:
            older.status = "SUPERSEDED"
        return len(active[:-1])


# ─────────────────────────────────────────────────────────────────────
# Production adapter (delegates to Phase 2 BeliefStore)
# ─────────────────────────────────────────────────────────────────────

class Phase2BeliefAdapter:
    """Delegates to `app.subia.belief.store.get_belief_store()`.

    Beliefs are stored and found by their exact topic key. A failed lookup
    counts as "no belief", so the pipeline asks instead of asserting. A failed
    save raises: the caller must not report it as saved.
    """

    def __init__(self, store: Any = None) -> None:
        if store is None:
            try:
                from app.subia.belief.store import get_belief_store
                store = get_belief_store()
            except Exception:
                logger.warning("grounding: no belief store", exc_info=True)
        self._store = store

    @staticmethod
    def _project(b: Any) -> GroundedBelief:
        topic_key, _, value = b.content.partition(" = ")
        return GroundedBelief(
            belief_id=b.belief_id,
            topic_key=topic_key,
            value=value,
            evidence_sources=list(b.evidence_sources),
            confidence=b.confidence,
            status=b.belief_status,
            formed_at=str(b.formed_at),
        )

    def _found(self, search: str, what: str) -> list[GroundedBelief]:
        if self._store is None or not what:
            return []
        try:
            found = getattr(self._store, search)(what)
        except Exception:
            logger.warning("grounding: belief lookup failed", exc_info=True)
            return []
        return [self._project(belief) for belief in found]

    def find(self, topic_key: str) -> Optional[GroundedBelief]:
        """The newest active belief under exactly this key."""
        return next(iter(self._found("find_facts", topic_key)), None)

    def find_all_of(self, subject: str) -> list[GroundedBelief]:
        """The active beliefs about every figure of a company, of any day,
        newest first."""
        return self._found("find_facts_of", subject)

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
        formed_at: str = "",
    ) -> GroundedBelief:
        """Save a belief. Raises when it was not stored."""
        if self._store is None:
            raise RuntimeError("no belief store")
        return self._project(self._store.save_fact(
            topic_key, value, evidence_sources, confidence, formed_at,
        ))

    def retract(self, belief_id: str, reason: str, *, replaced_by: str = "") -> bool:
        """Withdraw a belief."""
        if self._store is None:
            return False
        try:
            return bool(self._store.retract_belief(belief_id, reason, replaced_by or None))
        except Exception:
            return False

    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int:
        """Mark all beliefs under this key but the newest as replaced. That is
        the surviving one, unless a later one was stored in the meantime."""
        if self._store is None:
            return 0
        return self._store.supersede_facts(topic_key)
