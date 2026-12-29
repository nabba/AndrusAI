"""
belief_store.py — HOT-3: Formal belief store with metacognitive update.

Implements Butlin et al. (2025) HOT-3: a general belief-formation system with
action selection guided by beliefs and metacognitive updating when monitoring
flags issues.

Beliefs are PostgreSQL-backed with pgvector for semantic search. Unlike the
existing ChromaDB belief_state.py (which tracks agent working states), this
stores inspectable, mutable EPISTEMIC beliefs about the world, task strategies,
user preferences, and agent capabilities.

DGM Safety: HUMANIST_CONSTITUTION constraints are checked during action selection
and cannot be overridden by belief state. The constitution sits above beliefs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ── Domain constants ────────────────────────────────────────────────────────

VALID_DOMAINS = frozenset({
    "task_strategy", "user_model", "self_model",
    "world_model", "agent_capability", "environment",
})

VALID_STATUSES = frozenset({"ACTIVE", "SUSPENDED", "RETRACTED", "SUPERSEDED"})

# A fact is stored as "<key> = <value>" and found by its key, word for word.
FACT_DOMAIN = "world_model"
_FACT_SEPARATOR = " = "
# For another session that replaces facts about the same company. The gateway
# answers nobody while it waits.
_LONGEST_WAIT = "2s"


def _is_user_correction(evidence: list | None) -> bool:
    """A correction from the user holds until the user gives a newer one."""
    return any(
        isinstance(e, dict) and e.get("source") == "user_correction"
        for e in (evidence or [])
    )


@dataclass
class Belief:
    """An inspectable, mutable epistemic belief."""
    belief_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    content: str = ""
    content_embedding: list[float] = field(default_factory=list)
    domain: str = "world_model"
    confidence: float = 0.5
    evidence_sources: list[dict] = field(default_factory=list)
    formed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_validated: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_updated: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metacognitive_flags: list[dict] = field(default_factory=list)
    update_history: list[dict] = field(default_factory=list)
    belief_status: str = "ACTIVE"
    superseded_by: str | None = None

    def to_dict(self) -> dict:
        return {
            "belief_id": self.belief_id,
            "content": self.content[:300],
            "domain": self.domain,
            "confidence": round(self.confidence, 3),
            "belief_status": self.belief_status,
            "evidence_count": len(self.evidence_sources),
            "formed_at": self.formed_at.isoformat() if self.formed_at else "",
            "last_validated": self.last_validated.isoformat() if self.last_validated else "",
            "updates": len(self.update_history),
        }

@dataclass
class MetacognitiveUpdate:
    """Record of a belief update from metacognitive monitoring."""
    update_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    source_belief_id: str = ""
    trigger: str = "COGITO_CYCLE"      # COGITO_CYCLE | PREDICTION_ERROR | BEHAVIORAL_MISMATCH | BROADCAST_REACTION | EXTERNAL_EVIDENCE
    observation: str = ""
    action_taken: str = "NO_CHANGE"    # CONFIDENCE_ADJUSTED | BELIEF_SUSPENDED | BELIEF_RETRACTED | BELIEF_REVISED | NO_CHANGE
    old_confidence: float = 0.0
    new_confidence: float = 0.0
    reasoning: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict:
        return {
            "update_id": self.update_id,
            "source_belief_id": self.source_belief_id,
            "trigger": self.trigger,
            "action_taken": self.action_taken,
            "old_confidence": round(self.old_confidence, 3),
            "new_confidence": round(self.new_confidence, 3),
            "reasoning": self.reasoning[:200],
        }

class BeliefStore:
    """PostgreSQL-backed belief store with semantic search and metacognitive updating."""

    def __init__(self):
        from app.consciousness.config import load_config
        self._config = load_config()

    def form_belief(self, content: str, domain: str, confidence: float = 0.5,
                    evidence: list[dict] = None,
                    min_evidence: int = 1, dedup_threshold: float = 0.85,
                    ) -> Belief | None:
        """Create a new belief from evidence, with dedup + evidence threshold.

        Anti-proliferation measures:
        1. Similarity dedup: if existing belief in same domain has cosine > dedup_threshold,
           merge evidence and update confidence instead of creating new belief.
        2. Evidence threshold: require at least min_evidence sources OR confidence >= 0.5.

        Returns Belief (new or updated) or None on failure.
        """
        if domain not in VALID_DOMAINS:
            logger.warning(f"belief_store: invalid domain '{domain}'")
            return None

        evidence = evidence or []

        # Evidence threshold: reject beliefs with insufficient grounding
        if len(evidence) < min_evidence and confidence < 0.5:
            logger.debug(f"belief_store: rejected belief [{domain}] — "
                         f"evidence={len(evidence)} < {min_evidence} and conf={confidence:.2f} < 0.5")
            return None

        try:
            from app.memory.chromadb_manager import embed
            embedding = embed(content[:500])
        except Exception:
            embedding = []

        # Similarity dedup: check for existing similar belief in same domain
        if embedding:
            try:
                existing = self.query_relevant(content[:500], domain=domain, n=1,
                                               min_confidence=0.0)
                if existing:
                    from app.subia.scene.buffer import _cosine_sim
                    sim = _cosine_sim(embedding, existing[0].content_embedding)
                    if sim >= dedup_threshold:
                        # Merge: update existing belief instead of creating new
                        merged = existing[0]
                        # Combine evidence (dedup by source)
                        existing_sources = {str(e): e for e in (merged.evidence_sources or [])}
                        for e in evidence:
                            existing_sources[str(e)] = e
                        merged.evidence_sources = list(existing_sources.values())
                        # Nudge confidence toward new value (weighted average)
                        merged.confidence = round(
                            min(1.0, merged.confidence * 0.7 + confidence * 0.3), 3
                        )
                        self._persist_belief(merged)
                        logger.info(
                            f"belief_store: merged into existing [{domain}] "
                            f"sim={sim:.2f} conf={merged.confidence:.2f}: {content[:40]}"
                        )
                        return merged
            except Exception:
                pass  # Dedup check failed — proceed with new belief

        belief = Belief(
            content=content,
            content_embedding=embedding,
            domain=domain,
            confidence=max(0.0, min(1.0, confidence)),
            evidence_sources=evidence,
        )

        self._persist_belief(belief)
        logger.info(f"belief_store: formed belief [{domain}] conf={confidence:.2f}: {content[:60]}")
        return belief

    def save_fact(self, key: str, value: str, evidence: list[dict],
                  confidence: float) -> Belief:
        """Store one fact under an exact key. Raises when it was not stored."""
        from app.control_plane.db import after_commit

        belief = self._insert_fact(key, value, evidence, confidence)
        after_commit(lambda: self._make_searchable(belief))
        return belief

    def replace_facts(
        self, whose: str, choose: Callable[[list[Belief]], tuple[str, list[str]]],
        value: str, evidence: list[dict], confidence: float,
    ) -> int:
        """Store one fact about ``whose`` in place of others. Returns how many
        it replaced. Raises when it was not stored; then nothing is changed.

        ``choose`` gets the active facts about ``whose``. It returns the key of
        the new one and the ids of those that it replaces, or raises. Until all
        is stored, nobody else can do this for ``whose``, on any server."""
        from app.control_plane.db import after_commit, execute_required, transaction

        lock = int.from_bytes(
            hashlib.sha256(f"{FACT_DOMAIN}:{whose}".encode()).digest()[:8],
            "big", signed=True)
        with transaction():
            execute_required("SELECT set_config('lock_timeout', %s, true)", (_LONGEST_WAIT,))
            execute_required("SELECT pg_advisory_xact_lock(%s)", (lock,))
            key, old_ids = choose(self.find_facts_of(whose))
            belief = self._insert_fact(key, value, evidence, confidence)
            replaced = [old_id for old_id in old_ids if execute_required(
                """
                UPDATE beliefs
                SET belief_status = 'SUPERSEDED', superseded_by = %s,
                    last_updated = clock_timestamp()
                WHERE belief_id = %s AND belief_status = 'ACTIVE'
                RETURNING belief_id
                """,
                (belief.belief_id, old_id), fetch=True,
            )]
            # Not here: this can be part of another transaction.
            after_commit(lambda: self._make_searchable(belief))
            after_commit(lambda: self._mirror_replaced(replaced, belief.belief_id))
        return len(replaced)

    def _make_searchable(self, belief: Belief) -> None:
        """Add what only searches by meaning need. A fact is found by its key."""
        self._mirror(belief)
        try:
            from app.control_plane.db import execute_required
            from app.memory.chromadb_manager import embed
            belief.content_embedding = embed(belief.content[:500])
            if belief.content_embedding:
                execute_required(
                    "UPDATE beliefs SET content_embedding = %s::vector WHERE belief_id = %s",
                    (belief.content_embedding, belief.belief_id),
                )
        except Exception:
            logger.warning("belief_store: fact saved without embedding", exc_info=True)

    @staticmethod
    def _mirror_replaced(old_ids: list[str], new_id: str) -> None:
        try:
            from app.subia.belief import neo4j_mirror
            for old_id in old_ids:
                neo4j_mirror.mirror_belief(old_id, belief_status="SUPERSEDED")
                neo4j_mirror.mirror_supersession(old_id, new_id)
        except Exception:
            logger.debug("belief_store: neo4j mirror failed", exc_info=True)

    @staticmethod
    def _insert_fact(key: str, value: str, evidence: list[dict],
                     confidence: float) -> Belief:
        from app.control_plane.db import execute_required

        belief = Belief(
            content=f"{key}{_FACT_SEPARATOR}{value}",
            domain=FACT_DOMAIN,
            confidence=max(0.0, min(1.0, confidence)),
            evidence_sources=list(evidence),
        )
        rows = execute_required(
            """
            INSERT INTO beliefs
                (belief_id, content, domain, confidence, evidence_sources,
                 formed_at, last_validated, last_updated, belief_status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp(), %s)
            RETURNING belief_id
            """,
            (
                belief.belief_id, belief.content, belief.domain, belief.confidence,
                json.dumps(belief.evidence_sources), belief.formed_at,
                belief.last_validated, belief.belief_status,
            ),
            fetch=True,
        )
        if not rows:
            raise RuntimeError("the database did not confirm the new belief")
        return belief

    def find_facts(self, key: str) -> list[Belief]:
        """Return the active facts under exactly ``key``, newest first."""
        start = f"{key}{_FACT_SEPARATOR}"
        return self._active_facts("substr(content, 1, length(%s)) = %s", start, start)

    def find_facts_of(self, whose: str) -> list[Belief]:
        """Return the active facts under every key that names ``whose``, newest
        first: ``share_price@tallink`` and ``share_price@tallink::2022-04-14``.
        Also those of names with more words, ``share_price@bv_tallink``: only the
        caller knows whether that is the same one."""
        words = whose.split("_")
        pattern = "%".join(re.sub(r"([!%])", r"!\1", word) for word in words)
        found = self._active_facts("content LIKE %s ESCAPE '!'", f"%@%{pattern}%")

        def has_all_words(fact: Belief) -> bool:
            key = fact.content.partition(_FACT_SEPARATOR)[0].partition("::")[0]
            name = iter(key.partition("@")[2].split("_"))
            return all(word in name for word in words)      # in this order

        return [fact for fact in found if has_all_words(fact)]

    @staticmethod
    def _active_facts(condition: str, *values: str) -> list[Belief]:
        from app.control_plane.db import execute_required

        rows = execute_required(
            f"""
            SELECT belief_id, content, domain, confidence, evidence_sources,
                   formed_at, belief_status
            FROM beliefs
            WHERE belief_status = 'ACTIVE' AND domain = %s
              AND {condition}
            ORDER BY formed_at DESC, belief_id DESC
            """,
            (FACT_DOMAIN, *values),
            fetch=True,
        )
        return [
            Belief(**{**row, "belief_id": str(row["belief_id"]),
                      "evidence_sources": row["evidence_sources"] or []})
            for row in rows
        ]

    def supersede_facts(self, key: str) -> int:
        """Mark every active fact under ``key`` as replaced by the newest one.
        Returns how many there were.

        The newest is the one that was formed last, not the one stored last:
        of two corrections at the same moment, the older can be stored late."""
        from app.control_plane.db import after_commit, execute_required

        start = f"{key}{_FACT_SEPARATOR}"
        newest = execute_required(
            """
            SELECT belief_id FROM beliefs
            WHERE belief_status = 'ACTIVE' AND domain = %s
              AND substr(content, 1, length(%s)) = %s
            ORDER BY formed_at DESC, belief_id DESC
            LIMIT 1
            """,
            (FACT_DOMAIN, start, start),
            fetch=True,
        )
        if not newest:
            return 0
        surviving_id = str(newest[0]["belief_id"])
        rows = execute_required(
            """
            UPDATE beliefs
            SET belief_status = 'SUPERSEDED', superseded_by = %s, last_updated = clock_timestamp()
            WHERE belief_status = 'ACTIVE' AND domain = %s AND belief_id <> %s
              AND substr(content, 1, length(%s)) = %s
              AND (formed_at, belief_id) <
                  (SELECT formed_at, belief_id FROM beliefs WHERE belief_id = %s)
            RETURNING belief_id
            """,
            (surviving_id, FACT_DOMAIN, surviving_id, start, start, surviving_id),
            fetch=True,
        )
        replaced = [str(row["belief_id"]) for row in rows]
        after_commit(lambda: self._mirror_replaced(replaced, surviving_id))
        return len(replaced)

    def query_relevant(self, query: str, domain: str = None, n: int = 5,
                       min_confidence: float = 0.0) -> list[Belief]:
        """Semantic search for beliefs relevant to a query."""
        try:
            from app.memory.chromadb_manager import embed
            from app.control_plane.db import execute

            q_emb = embed(query[:500])

            sql = """
                SELECT belief_id, content, domain, confidence, evidence_sources,
                       formed_at, last_validated, last_updated, belief_status, update_history,
                       1 - (content_embedding <=> %s::vector) AS similarity
                FROM beliefs
                WHERE belief_status = 'ACTIVE'
                  AND confidence >= %s
            """
            params = [q_emb, min_confidence]

            if domain:
                sql += " AND domain = %s"
                params.append(domain)

            sql += " ORDER BY content_embedding <=> %s::vector LIMIT %s"
            params.extend([q_emb, n])

            rows = execute(sql, tuple(params), fetch=True)
            if not rows:
                return []

            beliefs = []
            for r in (rows or []):
                # Apply confidence decay for unvalidated beliefs
                raw_conf = r.get("confidence", 0.5) if isinstance(r, dict) else 0.5
                last_val = r.get("last_validated") if isinstance(r, dict) else None
                evidence = r.get("evidence_sources") if isinstance(r, dict) else None
                effective_conf = (
                    raw_conf if _is_user_correction(evidence)
                    else self._apply_confidence_decay(raw_conf, last_val)
                )

                beliefs.append(Belief(
                    belief_id=str(r.get("belief_id", "")) if isinstance(r, dict) else "",
                    content=r.get("content", "") if isinstance(r, dict) else "",
                    domain=r.get("domain", "") if isinstance(r, dict) else "",
                    confidence=effective_conf,
                    evidence_sources=r.get("evidence_sources", []) if isinstance(r, dict) else [],
                    belief_status=r.get("belief_status", "ACTIVE") if isinstance(r, dict) else "ACTIVE",
                ))
            return beliefs

        except Exception as e:
            logger.debug(f"belief_store: query failed: {e}")
            return []

    def update_confidence(self, belief_id: str, delta: float,
                          trigger: str, reasoning: str) -> MetacognitiveUpdate | None:
        """Adjust belief confidence. Asymmetric: decay faster than growth.

        A correction from the user is not lowered: time passing or a failed
        task says nothing against it. A belief that was replaced or withdrawn
        is not changed: it would count as true again.
        """
        try:
            from app.control_plane.db import after_commit, execute

            rows = execute(
                "SELECT confidence, evidence_sources FROM beliefs WHERE belief_id = %s",
                (belief_id,), fetch=True,
            )
            if not rows:
                return None
            if delta < 0 and isinstance(rows[0], dict) and _is_user_correction(
                rows[0].get("evidence_sources")
            ):
                return None

            old_conf = rows[0].get("confidence", 0.5) if isinstance(rows[0], dict) else 0.5

            # Asymmetric: disconfirmation at full rate, confirmation at reduced rate
            if delta < 0:
                effective_delta = delta  # Full penalty
            else:
                effective_delta = delta * (self._config.confirmation_rate / self._config.disconfirmation_rate)

            new_conf = max(0.0, min(1.0, old_conf + effective_delta))

            # Determine action
            action = "CONFIDENCE_ADJUSTED"
            new_status = "ACTIVE"
            if new_conf < self._config.belief_suspension_threshold:
                action = "BELIEF_SUSPENDED"
                new_status = "SUSPENDED"

            updated = execute(
                """
                UPDATE beliefs
                SET confidence = %s, last_updated = clock_timestamp(), belief_status = %s
                WHERE belief_id = %s AND belief_status IN ('ACTIVE', 'SUSPENDED')
                RETURNING belief_id
                """,
                (new_conf, new_status, belief_id), fetch=True,
            )
            if not updated:
                return None

            # Mirror confidence + status changes to Neo4j (best-effort).
            def mirror() -> None:
                from app.subia.belief import neo4j_mirror
                neo4j_mirror.mirror_belief(
                    belief_id,
                    confidence=new_conf,
                    belief_status=new_status,
                )

            after_commit(mirror)

            update = MetacognitiveUpdate(
                source_belief_id=belief_id,
                trigger=trigger,
                observation=reasoning[:500],
                action_taken=action,
                old_confidence=old_conf,
                new_confidence=new_conf,
                reasoning=reasoning,
            )
            self._persist_update(update)
            return update

        except Exception as e:
            logger.debug(f"belief_store: update_confidence failed: {e}")
            return None

    def validate_belief(self, belief_id: str) -> None:
        """Mark a belief as recently validated (resets confidence decay clock)."""
        try:
            from app.control_plane.db import execute
            execute(
                "UPDATE beliefs SET last_validated = NOW() WHERE belief_id = %s",
                (belief_id,),
            )
        except Exception:
            pass

    def get_oldest_unvalidated(self, n: int = 3) -> list[Belief]:
        """Get N oldest unvalidated ACTIVE beliefs for mandatory review."""
        try:
            from app.control_plane.db import execute
            rows = execute(
                """
                SELECT belief_id, content, domain, confidence, last_validated
                FROM beliefs
                WHERE belief_status = 'ACTIVE'
                ORDER BY last_validated ASC
                LIMIT %s
                """,
                (n,), fetch=True,
            )
            return [
                Belief(
                    belief_id=str(r.get("belief_id", "")),
                    content=r.get("content", ""),
                    domain=r.get("domain", ""),
                    confidence=r.get("confidence", 0.5),
                    last_validated=r.get("last_validated"),
                ) for r in (rows or []) if isinstance(r, dict)
            ]
        except Exception:
            return []

    def suspend_belief(self, belief_id: str, reason: str) -> MetacognitiveUpdate | None:
        """Suspend a belief (confidence below threshold)."""
        return self.update_confidence(
            belief_id, delta=-1.0, trigger="COGITO_CYCLE",
            reasoning=f"Suspended: {reason}",
        )

    def retract_belief(self, belief_id: str, reason: str,
                       replacement_id: str = None) -> MetacognitiveUpdate | None:
        """Retract a belief (strong contradicting evidence). None when that was
        not stored: then it is not retracted in Neo4j either."""
        try:
            from app.control_plane.db import after_commit, execute
            retracted = execute(
                """
                UPDATE beliefs
                SET belief_status = 'RETRACTED', superseded_by = %s, last_updated = clock_timestamp()
                WHERE belief_id = %s
                RETURNING belief_id
                """,
                (replacement_id, belief_id), fetch=True,
            )
            if not retracted:
                return None

            # Mirror retraction + supersession edge to Neo4j (best-effort).
            def mirror() -> None:
                from app.subia.belief import neo4j_mirror
                neo4j_mirror.mirror_belief(belief_id, belief_status="RETRACTED")
                if replacement_id:
                    neo4j_mirror.mirror_supersession(belief_id, replacement_id)

            after_commit(mirror)

            update = MetacognitiveUpdate(
                source_belief_id=belief_id,
                trigger="EXTERNAL_EVIDENCE",
                observation=reason[:500],
                action_taken="BELIEF_RETRACTED",
                old_confidence=0.0,
                new_confidence=0.0,
                reasoning=reason,
            )
            self._persist_update(update)
            return update
        except Exception:
            return None

    def get_supersession_chain(self, belief_id: str, max_depth: int = 20) -> list[dict]:
        """Walk the supersession chain forward from `belief_id` via Neo4j.

        Returns the chain oldest-to-newest. Each element has belief_id,
        domain, confidence, belief_status. The starting belief is index 0;
        the terminal (current) belief is the last element.

        Returns [] if Neo4j is unavailable (PostgreSQL `superseded_by`
        column remains the source of truth — callers needing a chain when
        Neo4j is down should walk that recursively).
        """
        try:
            from app.subia.belief import neo4j_mirror
            return neo4j_mirror.get_supersession_chain(belief_id, max_depth=max_depth)
        except Exception as e:
            logger.debug(f"belief_store: get_supersession_chain failed: {e}")
            return []

    def get_stats(self) -> dict:
        """Dashboard stats: belief counts by status and domain."""
        try:
            from app.control_plane.db import execute
            rows = execute(
                """
                SELECT belief_status, domain, COUNT(*) as cnt,
                       AVG(confidence) as avg_conf
                FROM beliefs
                GROUP BY belief_status, domain
                """,
                fetch=True,
            )
            return {"belief_stats": rows or []}
        except Exception:
            return {"belief_stats": []}

    def _apply_confidence_decay(self, stored_confidence: float,
                                 last_validated) -> float:
        """Apply time-based confidence decay for unvalidated beliefs."""
        if not last_validated:
            return stored_confidence
        try:
            now = datetime.now(timezone.utc)
            if hasattr(last_validated, "timestamp"):
                age_hours = (now - last_validated).total_seconds() / 3600
            else:
                return stored_confidence
            # Decay: ~0.5% per cycle (1 cycle ≈ 1 task ≈ minutes)
            # Convert to hours: very slow decay
            cycles_approx = age_hours / 0.5  # Assume ~30 min per cycle
            decay = self._config.confidence_decay_factor ** cycles_approx
            return round(stored_confidence * decay, 4)
        except Exception:
            return stored_confidence

    def _persist_belief(self, belief: Belief) -> None:
        """Store belief to PostgreSQL, then mirror to Neo4j (best-effort). Not
        when it was not stored: nothing would remove it from there."""
        try:
            from app.control_plane.db import after_commit, execute
            stored = execute(
                """
                INSERT INTO beliefs
                    (belief_id, content, content_embedding, domain, confidence,
                     evidence_sources, formed_at, last_validated, last_updated,
                     belief_status)
                VALUES (%s, %s, %s::vector, %s, %s, %s, %s, %s, clock_timestamp(), %s)
                RETURNING belief_id
                """,
                (
                    belief.belief_id,
                    belief.content[:2000],
                    belief.content_embedding or None,
                    belief.domain,
                    belief.confidence,
                    json.dumps(belief.evidence_sources),
                    belief.formed_at,
                    belief.last_validated,
                    belief.belief_status,
                ),
                fetch=True,
            )
        except Exception:
            logger.debug("belief_store: persist failed", exc_info=True)
            return
        if stored:
            after_commit(lambda: self._mirror(belief))

    @staticmethod
    def _mirror(belief: Belief) -> None:
        """Copy a belief to Neo4j as a :Belief node. Best-effort; SQL is
        authoritative."""
        try:
            from app.subia.belief import neo4j_mirror
            neo4j_mirror.mirror_belief(
                belief.belief_id,
                domain=belief.domain,
                confidence=belief.confidence,
                belief_status=belief.belief_status,
                formed_at=belief.formed_at,
            )
        except Exception:
            logger.debug("belief_store: neo4j mirror failed", exc_info=True)

    def _persist_update(self, update: MetacognitiveUpdate) -> None:
        """Store metacognitive update to PostgreSQL."""
        try:
            from app.control_plane.db import execute
            execute(
                """
                INSERT INTO metacognitive_updates
                    (update_id, source_belief_id, trigger, observation,
                     action_taken, old_confidence, new_confidence, reasoning)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    update.update_id,
                    update.source_belief_id,
                    update.trigger,
                    update.observation[:2000],
                    update.action_taken,
                    update.old_confidence,
                    update.new_confidence,
                    update.reasoning[:2000],
                ),
            )
        except Exception:
            logger.debug("belief_store: update persist failed", exc_info=True)

# ── Module-level singleton ──────────────────────────────────────────────────

_store: BeliefStore | None = None

def get_belief_store() -> BeliefStore:
    global _store
    if _store is None:
        _store = BeliefStore()
    return _store
