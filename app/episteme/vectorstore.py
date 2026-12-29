"""
episteme/vectorstore.py — ChromaDB vector store for research/metacognitive knowledge.

Follows the PhilosophyStore pattern exactly.
"""

from __future__ import annotations

import logging
from pathlib import Path

import chromadb

from app.episteme import config

logger = logging.getLogger(__name__)


class EpistemeStore:
    """Persistent vector store for research papers and design knowledge.

    Metadata schema per chunk:
        source_file, author, paper_type, domain, epistemic_status,
        date, title, section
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
            "EpistemeStore initialized: %d chunks in '%s' at '%s'",
            self._collection.count(), self.collection_name, persist_dir,
        )

    def add_documents(
        self,
        chunks: list[str],
        metadatas: list[dict],
        ids: list[str] | None = None,
    ) -> int:
        if not chunks:
            return 0
        if len(chunks) != len(metadatas):
            raise ValueError("chunks and metadatas must have same length")

        from app.memory.library_store import passage_ids, write_passages

        if ids is None:
            source = str(metadatas[0].get("source_file", ""))
            ids = passage_ids("epi", source, chunks)

        added = write_passages("episteme", self._collection, ids, chunks, metadatas)
        logger.info(
            "Ingested %d chunks. Collection total: %d",
            added, self._collection.count(),
        )
        return added

    def replace_source(
        self, source_file: str, chunks: list[str], metadatas: list[dict],
    ) -> int:
        """Store a new version of a text, then remove its old version.

        If embedding or storing fails, the old version is still there.
        Returns number of chunks stored.
        """
        from app.memory.library_store import (
            matching_ids, passage_ids, replace_passages,
        )

        if not chunks:
            return 0
        return replace_passages(
            "episteme", self._collection,
            lambda: matching_ids("episteme", self._collection, {"source_file": source_file}),
            passage_ids("epi", source_file, chunks), chunks, metadatas,
        )

    def query(
        self,
        query_text: str,
        n_results: int = config.DEFAULT_TOP_K,
        where_filter: dict | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
    ) -> list[dict]:
        """Search. Leaves out lessons that are not to be used in an answer."""
        from app.self_improvement.lessons import best_current, free_to_use

        return best_current(
            lambda n: self.search_all(query_text, n, free_to_use(where_filter), min_score),
            n_results)

    def search_all(
        self,
        query_text: str,
        n_results: int = config.DEFAULT_TOP_K,
        where_filter: dict | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
    ) -> list[dict]:
        """Search, also in the lessons that are not for use."""
        count = self._collection.count()
        if count == 0:
            return []

        from app.memory.chromadb_manager import embed

        query_params: dict = {
            "query_embeddings": [embed(query_text)],
            "n_results": min(n_results, count),
            "include": ["documents", "metadatas", "distances"],
        }
        if where_filter:
            query_params["where"] = where_filter

        try:
            results = self._collection.query(**query_params)
        except Exception as e:
            logger.error("Episteme query failed: %s", e)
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
        except Exception:
            return self.query(query_text, n_results, where_filter, min_score)

        from app.retrieval.config import RERANK_TOP_K_INPUT
        candidates = self.query(query_text, RERANK_TOP_K_INPUT, where_filter, min_score)
        if not candidates:
            return []
        return rerank(query_text, candidates, top_k=n_results)

    def remove_by_source(self, source_file: str) -> int:
        """Remove all chunks from a specific source file."""
        from app.memory.library_store import delete_passages, matching_ids

        removed = delete_passages(
            "episteme", self._collection,
            lambda: matching_ids("episteme", self._collection, {"source_file": source_file}))
        logger.info("Removed %d chunks from '%s'", removed, source_file)
        return removed

    def get_stats(self) -> dict:
        count = self._collection.count()
        paper_types: set[str] = set()
        authors: set[str] = set()
        titles: set[str] = set()
        source_files: set[str] = set()

        if count > 0:
            all_data = self._collection.get(include=["metadatas"])
            if all_data and all_data["metadatas"]:
                for meta in all_data["metadatas"]:
                    paper_types.add(meta.get("paper_type", "Unknown"))
                    authors.add(meta.get("author", "Unknown"))
                    titles.add(meta.get("title", "Unknown"))
                    source_files.add(meta.get("source_file", "Unknown"))

        return {
            "collection_name": self.collection_name,
            "total_chunks": count,
            "total_texts": len(source_files - {"Unknown"}),
            "paper_types": sorted(paper_types - {"Unknown"}),
            "authors": sorted(authors - {"Unknown"}),
            "titles": sorted(titles - {"Unknown"}),
            "persist_dir": str(self.persist_dir),
        }

    def list_texts(self) -> list[dict]:
        count = self._collection.count()
        if count == 0:
            return []

        all_data = self._collection.get(include=["metadatas"])
        if not all_data or not all_data["metadatas"]:
            return []

        by_source: dict[str, dict] = {}
        chunk_counts: dict[str, int] = {}
        for meta in all_data["metadatas"]:
            sf = meta.get("source_file", "Unknown")
            chunk_counts[sf] = chunk_counts.get(sf, 0) + 1
            if sf not in by_source:
                by_source[sf] = {
                    "filename": sf,
                    "title": meta.get("title", sf),
                    "author": meta.get("author", "Unknown"),
                    "paper_type": meta.get("paper_type", "Unknown"),
                    "domain": meta.get("domain", "Unknown"),
                }

        for sf, info in by_source.items():
            info["chunks"] = chunk_counts.get(sf, 0)

        return sorted(by_source.values(), key=lambda d: d["title"])

    def reset_collection(self) -> None:
        logger.warning("Resetting episteme collection '%s'!", self.collection_name)
        from app.memory.library_store import empty_collection
        self._collection = empty_collection("episteme", self._client, self._collection)


_store: EpistemeStore | None = None

def get_store() -> EpistemeStore:
    global _store
    if _store is None:
        _store = EpistemeStore()
    return _store
