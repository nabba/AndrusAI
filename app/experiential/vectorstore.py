"""
experiential/vectorstore.py — ChromaDB vector store for journal entries.

Follows the PhilosophyStore pattern.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

import chromadb

from app.experiential import config

logger = logging.getLogger(__name__)


class ExperientialStore:
    """Persistent vector store for experiential journal entries.

    Metadata schema per chunk:
        source_file, entry_type, agent, task_id, emotional_valence,
        epistemic_status, created_at
    """

    def __init__(
        self,
        persist_dir: str = config.CHROMA_PERSIST_DIR,
        collection_name: str = config.COLLECTION_NAME,
    ):
        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.collection_name = collection_name

        # Guarded, process-cached client (NOT a raw chromadb.PersistentClient):
        # the IDLE_SCHEDULER_ROLE=worker guard fail-closes here so a worker job
        # can't dual-write this KB (§55), and it caches one Rust client per KB
        # path (§83 leak fix). Mirrors knowledge_base (migrated 2026-06-01).
        from app.memory.chromadb_manager import get_client_for_path
        self._client = get_client_for_path(str(self.persist_dir))
        # A vector length (dimension) mismatch is logged there, never "fixed"
        # by deleting the collection.
        from app.memory.library_store import open_collection
        col = open_collection(self._client, self.collection_name)

        self._collection = col
        logger.info(
            "ExperientialStore initialized: %d entries in '%s'",
            self._collection.count(), self.collection_name,
        )

    def add_entry(
        self,
        text: str,
        metadata: dict,
        entry_id: str | None = None,
    ) -> bool:
        """Add a single journal entry."""
        if not text.strip():
            return False

        if entry_id is None:
            entry_id = f"exp_{uuid.uuid4().hex}"

        # Ensure immutable epistemic status.
        metadata.setdefault("epistemic_status", "subjective/phenomenological")

        from app.memory.chromadb_manager import embed
        from app.memory.library_store import library_lock, write_passages
        ids, texts, labels = [entry_id], [text], [metadata]
        try:
            embed(text)  # can take a while: once kept there, not in the lock
            with library_lock("experiential"):
                # Some writers name an entry by the second, and save a file of
                # that name next. An earlier entry that has it gets another.
                earlier = self._collection.get(
                    ids=[entry_id], include=["documents", "metadatas"])
                if any(kept != text for kept in earlier.get("documents") or []):
                    ids.append(f"{entry_id}_{uuid.uuid4().hex[:8]}")
                    texts += earlier["documents"]
                    labels += earlier["metadatas"]
                write_passages("experiential", self._collection, ids, texts, labels)
                for name in ids[1:]:
                    file = Path(config.ENTRIES_DIR) / f"{entry_id}.md"
                    if file.exists():
                        file.replace(file.with_name(f"{name}.md"))
            return True
        except Exception as e:
            logger.error("Failed to add journal entry: %s", e)
            return False

    def add_documents(
        self,
        chunks: list[str],
        metadatas: list[dict],
        ids: list[str] | None = None,
    ) -> int:
        if not chunks:
            return 0

        if ids is None:
            ids = [f"exp_{uuid.uuid4().hex}" for _ in chunks]

        for m in metadatas:
            m.setdefault("epistemic_status", "subjective/phenomenological")

        from app.memory.library_store import write_passages
        return write_passages("experiential", self._collection, ids, chunks, metadatas)

    def query(
        self,
        query_text: str,
        n_results: int = config.DEFAULT_TOP_K,
        where_filter: dict | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
    ) -> list[dict]:
        count = self._collection.count()
        if count == 0:
            return []

        from app.memory.chromadb_manager import embed

        params: dict = {
            "query_embeddings": [embed(query_text)],
            "n_results": min(n_results, count),
            "include": ["documents", "metadatas", "distances"],
        }
        if where_filter:
            params["where"] = where_filter

        try:
            results = self._collection.query(**params)
        except Exception as e:
            logger.error("Experiential query failed: %s", e)
            return []

        formatted = []
        if results and results["documents"] and results["documents"][0]:
            for i, doc in enumerate(results["documents"][0]):
                distance = results["distances"][0][i] if results["distances"] else 1.0
                score = 1.0 - distance
                if score < min_score:
                    continue
                formatted.append({
                    "text": doc,
                    "metadata": results["metadatas"][0][i] if results["metadatas"] else {},
                    "score": round(score, 4),
                    "id": results["ids"][0][i] if results["ids"] else None,
                })
        return formatted

    def query_reranked(
        self,
        query_text: str,
        n_results: int = config.DEFAULT_TOP_K,
        where_filter: dict | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
    ) -> list[dict]:
        try:
            from app.retrieval.reranker import rerank
            from app.retrieval.temporal import apply_temporal_decay
        except Exception:
            return self.query(query_text, n_results, where_filter, min_score)

        from app.retrieval.config import RERANK_TOP_K_INPUT
        candidates = self.query(query_text, RERANK_TOP_K_INPUT, where_filter, min_score)
        if not candidates:
            return []

        # Journal entries benefit from recency — weight newer entries higher.
        candidates = apply_temporal_decay(candidates, timestamp_field="created_at")
        return rerank(query_text, candidates, top_k=n_results)

    def get_stats(self) -> dict:
        count = self._collection.count()
        entry_types: set[str] = set()
        agents: set[str] = set()

        if count > 0:
            all_data = self._collection.get(include=["metadatas"])
            if all_data and all_data["metadatas"]:
                for meta in all_data["metadatas"]:
                    entry_types.add(meta.get("entry_type", "Unknown"))
                    agents.add(meta.get("agent", "Unknown"))

        return {
            "collection_name": self.collection_name,
            "total_entries": count,
            "entry_types": sorted(entry_types - {"Unknown"}),
            "agents": sorted(agents - {"Unknown"}),
        }

    def reset_collection(self) -> None:
        from app.memory.library_store import empty_collection
        self._collection = empty_collection("experiential", self._client, self._collection)


_store: ExperientialStore | None = None

def get_store() -> ExperientialStore:
    global _store
    if _store is None:
        _store = ExperientialStore()
    return _store
