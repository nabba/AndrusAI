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

from .claims import same_company

logger = logging.getLogger(__name__)


@dataclass
class GroundedBelief:
    """Lightweight projection of a Phase 2 Belief, exposed to grounding."""
    belief_id: str
    topic_key: str                      # canonical key, e.g. "share_price@tallink::2022-04-14"
    value: str                          # normalized value, e.g. "0.595 EUR"
    evidence_sources: list = field(default_factory=list)
    confidence: float = 0.5
    status: str = "ACTIVE"              # mirrors Belief.belief_status
    formed_at: str = ""

    @property
    def form(self) -> str:
        """Of the company, e.g. "group". The key is without it: most companies
        are called with and without "Group"."""
        return next((source["form"] for source in self.evidence_sources
                     if isinstance(source, dict) and source.get("form")), "")

    def is_verified(self, *, min_confidence: float = 0.5) -> bool:
        return (
            self.status == "ACTIVE"
            and self.confidence >= min_confidence
            and bool(self.evidence_sources)
        )


class BeliefAdapter(Protocol):
    def find(self, topic_key: str) -> Optional[GroundedBelief]: ...
    def find_all(self, topic_key: str) -> list[GroundedBelief]:
        """The active beliefs under this key, newest first. There is more than
        one when companies share a name: "Porsche AG" and "Porsche SE"."""
        ...

    def find_all_days(self, about: str) -> list[GroundedBelief]:
        """The active beliefs about a figure, of any day, newest first."""
        ...

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
    ) -> GroundedBelief: ...
    def retract(self, belief_id: str, reason: str) -> bool: ...
    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int:
        """Mark the other beliefs under this key as replaced, if they are about
        the same company."""
        ...


def _of_the_same_company(beliefs: list[GroundedBelief], belief_id: str) -> list[GroundedBelief]:
    """Those that are about the company of one of them, that one included."""
    return [belief for one in beliefs if one.belief_id == belief_id
            for belief in beliefs if same_company(belief.form, one.form)]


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

    def find_all(self, topic_key: str) -> list[GroundedBelief]:
        return [b for bid in reversed(self._by_key.get(topic_key, []))
                if (b := self._by_id[bid]).status == "ACTIVE"]

    def find_all_days(self, about: str) -> list[GroundedBelief]:
        return sorted(
            (b for b in self._by_id.values() if b.status == "ACTIVE"
             and b.topic_key.partition("::")[0] == about),
            key=lambda b: b.formed_at or "", reverse=True,
        )

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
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
            formed_at=datetime.now(timezone.utc).isoformat(),
        )
        self._by_id[bid] = b
        self._by_key.setdefault(topic_key, []).append(bid)
        return b

    def retract(self, belief_id: str, reason: str) -> bool:
        b = self._by_id.get(belief_id)
        if not b:
            return False
        b.status = "RETRACTED"
        return True

    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int:
        others = [belief for belief in _of_the_same_company(
            self.find_all(topic_key), surviving_id) if belief.belief_id != surviving_id]
        for belief in others:
            belief.status = "SUPERSEDED"
        return len(others)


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

    def _all(self, topic_key: str, *, any_date: bool) -> list[GroundedBelief]:
        if self._store is None or not topic_key:
            return []
        try:
            found = self._store.find_facts(topic_key, any_date=any_date)
        except Exception:
            logger.warning("grounding: belief lookup failed", exc_info=True)
            return []
        return [self._project(belief) for belief in found]

    def find(self, topic_key: str) -> Optional[GroundedBelief]:
        """The newest active belief under exactly this key."""
        return next(iter(self.find_all(topic_key)), None)

    def find_all(self, topic_key: str) -> list[GroundedBelief]:
        """The active beliefs under exactly this key, newest first."""
        return self._all(topic_key, any_date=False)

    def find_all_days(self, about: str) -> list[GroundedBelief]:
        """The active beliefs about a figure, of any day, newest first."""
        return self._all(about, any_date=True)

    def upsert(
        self,
        topic_key: str,
        value: str,
        evidence_sources: list,
        *,
        confidence: float = 0.7,
    ) -> GroundedBelief:
        """Save a belief. Raises when it was not stored."""
        if self._store is None:
            raise RuntimeError("no belief store")
        return self._project(self._store.save_fact(
            topic_key, value, evidence_sources, confidence,
        ))

    def retract(self, belief_id: str, reason: str) -> bool:
        """Withdraw a belief."""
        if self._store is None:
            return False
        try:
            return bool(self._store.retract_belief(belief_id, reason))
        except Exception:
            return False

    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int:
        """Mark all beliefs under this key about this company but the newest as
        replaced. That is the surviving one, unless a later one was stored in
        the meantime."""
        if self._store is None:
            return 0
        return self._store.supersede_facts([belief.belief_id for belief in
            _of_the_same_company(self.find_all(topic_key), surviving_id)])
