"""BeliefAdapter — interface that the grounding pipeline talks to.

In production, this delegates to the existing Phase 2 BeliefStore
(`app/subia/belief/store.py`). In tests, the InMemoryBeliefAdapter
provides a clean stub. Decoupling like this lets the grounding
pipeline be unit-tested without ChromaDB / pgvector.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from .claims import full_form, name_and_form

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
        figure, at, whose = self.topic_key.partition("::")[0].partition("@")
        return f"{figure}{at}{name_and_form(whose)[0]}"

    @property
    def day(self) -> str:
        """Of which day it is, or ""."""
        return [*self.topic_key.split("::"), ""][1]

    @property
    def form(self) -> str:
        """Which company of that name, e.g. "ag". "" when that was not said."""
        about, _, form = [*self.topic_key.split("::"), "", ""][:3]
        return full_form([form, name_and_form(about.partition("@")[2])[1]])

    def is_of(self, subject: str) -> bool:
        """Whether it is about a company of that name."""
        return self.about.partition("@")[2] == subject

    def is_verified(self, *, min_confidence: float = 0.5) -> bool:
        return (
            self.status == "ACTIVE"
            and self.confidence >= min_confidence
            and bool(self.evidence_sources)
        )


# Gets the beliefs about a company, newest first. Returns the topic key of the
# new one and the ids of those that it replaces.
Choose = Callable[[list[GroundedBelief]], tuple[str, list[str]]]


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
    ) -> GroundedBelief: ...
    def retract(self, belief_id: str, reason: str) -> bool: ...
    def supersede_others(self, topic_key: str, surviving_id: str, reason: str) -> int: ...
    def replace(self, subject: str, choose: Choose, value: str,
                evidence_sources: list, *, confidence: float = 0.7) -> int:
        """Save a belief about a company in place of others, while nobody else
        does. Returns how many it replaced. Raises, and changes nothing, when
        it was not stored or ``choose`` raises."""
        ...


# ─────────────────────────────────────────────────────────────────────
# In-memory adapter (tests + offline fallback)
# ─────────────────────────────────────────────────────────────────────

class InMemoryBeliefAdapter:
    """Test-grade adapter. Keeps beliefs in a dict by topic_key."""

    def __init__(self) -> None:
        self._by_id: dict[str, GroundedBelief] = {}
        self._by_key: dict[str, list[str]] = {}    # topic_key → [belief_id]
        self._replacing = threading.Lock()

    def find(self, topic_key: str) -> Optional[GroundedBelief]:
        for bid in self._by_key.get(topic_key, []):
            b = self._by_id.get(bid)
            if b and b.status == "ACTIVE":
                return b
        return None

    def find_all_of(self, subject: str) -> list[GroundedBelief]:
        return sorted(
            # A copy: others may add beliefs meanwhile.
            (b for b in list(self._by_id.values()) if b.status == "ACTIVE" and b.is_of(subject)),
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
        n = 0
        for bid in list(self._by_key.get(topic_key, [])):
            if bid == surviving_id:
                continue
            b = self._by_id.get(bid)
            if b and b.status == "ACTIVE":
                b.status = "SUPERSEDED"
                n += 1
        return n

    def replace(self, subject: str, choose: Choose, value: str,
                evidence_sources: list, *, confidence: float = 0.7) -> int:
        with self._replacing:
            topic_key, replaced = choose(self.find_all_of(subject))
            self.upsert(topic_key, value, evidence_sources, confidence=confidence)
            for belief_id in replaced:
                self._by_id[belief_id].status = "SUPERSEDED"
        return len(replaced)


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
        return [belief for belief in self._found("find_facts_of", subject) if belief.is_of(subject)]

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
        """Mark all beliefs under this key but the newest as replaced. That is
        the surviving one, unless a later one was stored in the meantime."""
        if self._store is None:
            return 0
        return self._store.supersede_facts(topic_key)

    def replace(self, subject: str, choose: Choose, value: str,
                evidence_sources: list, *, confidence: float = 0.7) -> int:
        """Save a belief about a company in place of others, while nobody else
        does. Raises, and changes nothing, when that did not work."""
        if self._store is None:
            raise RuntimeError("no belief store")
        return self._store.replace_facts(
            subject, lambda facts: choose([
                belief for belief in map(self._project, facts) if belief.is_of(subject)]),
            value, evidence_sources, confidence)
