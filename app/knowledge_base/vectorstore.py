"""
Vector Store Layer (ChromaDB)

Persistent vector storage for enterprise knowledge.
All data stored on disk and survives process restarts.
"""

import json
import logging
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import chromadb

# Use direct module import to avoid circular dependency:
# __init__.py imports vectorstore → vectorstore imports __init__ (for config) → circular
import app.knowledge_base.config as config
from app.knowledge_base.ingestion import (
    DocumentChunk,
    IngestionResult,
    chunk_text,
    ingest_document,
)

logger = logging.getLogger(__name__)

# The temporary folder of an uploaded file starts with this.
UPLOAD_PREFIX = "kb_upload_"


class SeveralDocuments(ValueError):
    """A file name that several documents share, where one was meant."""

    def __init__(self, name: str, paths: list[str]) -> None:
        super().__init__(
            f"Several documents are called '{name}'. Name one by its path: "
            + ", ".join(paths)
        )


def _is_upload(labels: dict) -> bool:
    """Whether a passage came from an upload, going by its labels.

    Uploads stored before they were labelled are known by their folder: one
    that ``mkdtemp`` made in the system's temporary folder, with eight random
    characters. A folder of the owner's that is only called alike is not one.
    """
    if labels.get("uploaded"):
        return True
    folder = Path(labels.get("source_path", "")).parent
    return (
        folder.parent == Path(tempfile.gettempdir())
        and re.fullmatch(UPLOAD_PREFIX + "[a-z0-9_]{8}", folder.name) is not None
    )


class KnowledgeStore:
    """
    Persistent enterprise knowledge base backed by ChromaDB.

    Usage:
        store = KnowledgeStore()
        store.add_document("/path/to/policy.pdf", category="policy")
        results = store.query("What is our refund policy?")
    """

    def __init__(
        self,
        persist_dir: str = config.CHROMA_PERSIST_DIR,
        collection_name: str = config.CHROMA_COLLECTION_NAME,
        embedding_model: str = config.EMBEDDING_MODEL,
    ):
        Path(persist_dir).mkdir(parents=True, exist_ok=True)

        # Reuse a CACHED PersistentClient for this KB path. ChromaDB 1.5.x is
        # Rust-backed: each PersistentClient spawns a tokio runtime + sqlx pool
        # (~55 threads + Rust memory). KnowledgeStore() is built at 14 hot-path
        # sites with NO singleton, so a fresh client per instance leaked those
        # runtimes until the 8 GB OOM. get_client_for_path caches one client per
        # resolved KB path (recycle-aware), still distinct from the memory
        # client at /app/workspace/memory. 2026-06-01.
        from app.memory.chromadb_manager import get_client_for_path
        self._client = get_client_for_path(persist_dir)

        # A vector length (dimension) mismatch is logged there, never "fixed"
        # by deleting the collection.
        from app.memory.library_store import open_collection
        col = open_collection(self._client, collection_name)

        self._collection = col
        self._collection_name = collection_name
        logger.info(
            f"KnowledgeStore initialized: {self._collection.count()} chunks "
            f"in collection '{collection_name}' at '{persist_dir}'"
        )

    def _ensure_collection(self):
        """Re-fetch collection if the cached reference points to a stale UUID."""
        try:
            self._collection.count()
        except Exception:
            self._collection = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
            )

    # ─────────────────────────────────────────────
    # Document Management
    # ─────────────────────────────────────────────

    def add_document(
        self,
        source: str,
        category: str = "general",
        tags: list[str] | None = None,
        chunk_size: int = config.CHUNK_SIZE,
        chunk_overlap: int = config.CHUNK_OVERLAP,
        replaces: str | None = None,
        uploaded: bool = False,
    ) -> IngestionResult:
        """Ingest a document and add its chunks to the knowledge base.

        An earlier copy from the same ``source``, and the document that
        ``replaces`` names by path or by file name if given, is removed once
        the new copy is stored.
        ``uploaded`` says that ``source`` is only a temporary copy, so that the
        document is known by its file name.
        """
        self._ensure_collection()
        if replaces:
            self._ids_of(replaces)      # refuse an ambiguous name before the work
        chunks, result = ingest_document(
            source=source,
            category=category,
            tags=tags,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

        if not result.success or not chunks:
            return result
        if uploaded:
            for chunk in chunks:
                chunk.metadata["uploaded"] = True

        from app.memory.library_store import matching_ids, replace_passages

        def old_ids() -> list[str]:
            ids = matching_ids("knowledge", self._collection, {"source_path": source})
            if replaces:
                ids += self._ids_of(replaces)
            if ids:
                logger.info(f"Source '{replaces or source}' already exists. Replacing.")
            return ids

        replace_passages(
            "knowledge", self._collection, old_ids,
            [c.chunk_id for c in chunks],
            [c.text for c in chunks],
            [c.metadata for c in chunks],
        )

        logger.info(f"Added {len(chunks)} chunks from '{result.source}'")
        return result

    def add_text(
        self,
        text: str,
        source_name: str = "manual_entry",
        category: str = "general",
        tags: list[str] | None = None,
    ) -> IngestionResult:
        """Add raw text directly to the knowledge base (no file needed).

        A second text under the same ``source_name`` replaces the first.
        """
        tags = tags or []
        now = datetime.now(timezone.utc).isoformat()

        text_chunks = chunk_text(text)
        if not text_chunks:
            return IngestionResult(
                source=source_name,
                format="text",
                chunks_created=0,
                total_characters=len(text),
                success=False,
                error="Text too short to produce meaningful chunks.",
            )

        chunks = []
        for i, chunk_content in enumerate(text_chunks):
            metadata = {
                "source": source_name,
                "source_path": f"manual://{source_name}",
                "format": "text",
                "category": category,
                "tags": json.dumps(tags),
                "chunk_index": i,
                "total_chunks": len(text_chunks),
                "ingested_at": now,
                "char_count": len(chunk_content),
            }
            chunks.append(DocumentChunk(text=chunk_content, metadata=metadata))

        from app.memory.library_store import matching_ids, replace_passages
        self._ensure_collection()
        replace_passages(
            "knowledge", self._collection,
            lambda: matching_ids(
                "knowledge", self._collection, {"source_path": f"manual://{source_name}"}),
            [c.chunk_id for c in chunks],
            [c.text for c in chunks],
            [c.metadata for c in chunks],
        )

        return IngestionResult(
            source=source_name,
            format="text",
            chunks_created=len(chunks),
            total_characters=len(text),
            success=True,
        )

    def remove_document(self, source: str) -> int:
        """Remove all chunks of a document, named by path or by file name.

        Raises ``SeveralDocuments`` if more than one document has that name.
        """
        from app.memory.library_store import delete_passages

        self._ensure_collection()
        removed = delete_passages(
            "knowledge", self._collection, lambda: self._ids_of(source))
        if removed:
            logger.info(f"Removed {removed} chunks from '{source}'")
        return removed

    def _ids_of(self, source: str) -> list[str]:
        """Passages of the document with this path or file name.

        Lists show the file name only, so a name that is no known path is
        looked up as a file name.
        """
        from app.memory.library_store import matching_ids

        return (matching_ids("knowledge", self._collection, {"source_path": source})
                or self._ids_by_name(source))

    def _ids_by_name(self, name: str) -> list[str]:
        """Passages of the one document with this file name.

        An upload is known by its name only: its path is a temporary folder.
        So all uploads under one name are versions of the same document.
        """
        from app.memory.library_store import matching_rows

        rows = matching_rows("knowledge", self._collection, {"source": name})
        labels = [entry for _, entry in rows.values()]
        documents = {
            None if _is_upload(entry) else entry.get("source_path", "")
            for entry in labels
        }
        if len(documents) > 1:
            raise SeveralDocuments(
                name, sorted({entry.get("source_path", "") for entry in labels}))
        return list(rows)

    # ─────────────────────────────────────────────
    # Retrieval
    # ─────────────────────────────────────────────

    def query(
        self,
        question: str,
        top_k: int = config.DEFAULT_TOP_K,
        category: str | None = None,
        tags: list[str] | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
        where_filter: dict | None = None,
    ) -> list[dict]:
        """Query the knowledge base and return relevant chunks with metadata."""
        if self._collection.count() == 0:
            return []

        if category:
            in_category = {"category": category}
            where_filter = ({"$and": [in_category, where_filter]}
                            if where_filter else in_category)

        from app.memory.chromadb_manager import _is_dimension_error, embed
        embedding = embed(question)
        try:
            results = self._collection.query(
                query_embeddings=[embedding],
                n_results=min(top_k, self._collection.count()),
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as e:
            if not _is_dimension_error(e):
                raise
            logger.error(
                "'%s' cannot be searched, its vectors have another length than "
                "the model's. The documents are kept: %s", self._collection.name, e)
            return []

        formatted = []
        for doc, meta, distance in zip(
            results["documents"][0],
            results["metadatas"][0],
            results["distances"][0],
        ):
            score = 1.0 - distance  # cosine distance -> similarity
            if score < min_score:
                continue

            if tags:
                chunk_tags = json.loads(meta.get("tags", "[]"))
                if not any(t in chunk_tags for t in tags):
                    continue

            formatted.append({
                "text": doc,
                "source": meta.get("source", "unknown"),
                "score": round(score, 4),
                "category": meta.get("category", ""),
                "chunk_index": meta.get("chunk_index", 0),
                "total_chunks": meta.get("total_chunks", 0),
                "ingested_at": meta.get("ingested_at", ""),
                "metadata": meta,
            })

        return formatted

    def query_reranked(
        self,
        question: str,
        top_k: int = config.DEFAULT_TOP_K,
        category: str | None = None,
        tags: list[str] | None = None,
        min_score: float = config.MIN_RELEVANCE_SCORE,
    ) -> list[dict]:
        """Two-stage retrieval: vector top-20 → temporal freshness → cross-encoder re-rank.

        Falls back to plain ``query()`` if the retrieval orchestrator is
        unavailable (graceful degradation).
        """
        try:
            from app.retrieval.reranker import rerank
            from app.retrieval.temporal import apply_temporal_decay
        except Exception:
            return self.query(question, top_k, category, tags, min_score)

        # Stage 1: broad vector retrieval.
        from app.retrieval.config import RERANK_TOP_K_INPUT
        candidates = self.query(
            question=question,
            top_k=RERANK_TOP_K_INPUT,
            category=category,
            tags=tags,
            min_score=min_score,
        )
        if not candidates:
            return []

        # Stage 1.5: temporal freshness weighting (enterprise docs have ingested_at).
        candidates = apply_temporal_decay(candidates, timestamp_field="ingested_at")

        # Stage 2: cross-encoder re-ranking.
        return rerank(question, candidates, top_k=top_k)

    # ─────────────────────────────────────────────
    # Inventory & Stats
    # ─────────────────────────────────────────────

    def list_documents(self) -> list[dict]:
        """List all unique documents in the knowledge base."""
        self._ensure_collection()
        all_data = self._collection.get(include=["metadatas"])
        if not all_data["metadatas"]:
            return []

        docs = {}
        for meta in all_data["metadatas"]:
            source_path = meta.get("source_path", "unknown")
            if source_path not in docs:
                docs[source_path] = {
                    "source": meta.get("source", "unknown"),
                    "source_path": source_path,
                    "format": meta.get("format", "unknown"),
                    "category": meta.get("category", "general"),
                    "tags": json.loads(meta.get("tags", "[]")),
                    "total_chunks": meta.get("total_chunks", 0),
                    "ingested_at": meta.get("ingested_at", ""),
                }

        return sorted(docs.values(), key=lambda d: d["ingested_at"], reverse=True)

    def stats(self) -> dict:
        """Return knowledge base statistics."""
        self._ensure_collection()
        docs = self.list_documents()
        all_data = self._collection.get(include=["metadatas"])

        categories = {}
        total_chars = 0
        for meta in all_data["metadatas"]:
            cat = meta.get("category", "general")
            categories[cat] = categories.get(cat, 0) + 1
            total_chars += meta.get("char_count", 0)

        return {
            "total_chunks": self._collection.count(),
            "total_documents": len(docs),
            "total_characters": total_chars,
            "estimated_tokens": total_chars // 4,
            "categories": categories,
            "documents": docs,
        }

    def reset(self) -> None:
        """Delete all data from the knowledge base."""
        self._ensure_collection()
        from app.memory.library_store import empty_collection
        self._collection = empty_collection("knowledge", self._client, self._collection)
        logger.warning("Knowledge base has been reset.")
