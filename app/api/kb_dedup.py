"""
kb_dedup.py — Shared duplicate-detection helper for KB upload paths.

User experience goal: re-uploading the same document MUST be a no-op or
an explicit "you already have this" error, never a silent re-ingest
that doubles the chunk count and pollutes search results.

Two layers of detection:

  1. **Filename collision** — fastest signal. If a file with the same
     name already exists (in the KB's texts directory or as a
     ``source_file`` metadata value in its ChromaDB collection),
     it's a duplicate.

  2. **Content hash collision** — catches renames. SHA-256 of the
     uploaded bytes is compared against the hashes of stored files
     and against ``content_hash`` metadata in chunk records (when
     present — older ingests didn't write this field, so the hash
     check only catches duplicates ingested AFTER this module was
     deployed).

Each upload handler calls ``find_duplicate(...)`` before invoking the
ingest function, then either:
  * Raises 409 Conflict with structured detail → user sees a clear
    error and can choose to overwrite explicitly.
  * Honors ``overwrite=true`` → removes the existing record(s) before
    ingesting the new copy.

Going forward, ingest functions also pass ``content_hash`` into chunk
metadata (helper function ``hash_for_metadata``) so future hash-based
checks work even when filenames change.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

logger = logging.getLogger(__name__)


# ── Hash helpers ──────────────────────────────────────────────────────────

def compute_content_hash(content: bytes) -> str:
    """Return the SHA-256 hex digest of ``content``.

    Stable across runs — same bytes → same hash forever. Used both
    for the duplicate check and for storing in chunk metadata so
    later uploads can be matched by content even after rename.
    """
    return hashlib.sha256(content).hexdigest()


def hash_for_metadata(content: bytes) -> dict[str, str]:
    """Helper for ingest functions: returns the metadata fields to
    embed in every chunk so future dedup checks can match by hash.

    Usage in a chunk-construction loop::

        meta = {
            **hash_for_metadata(file_bytes),
            "source_file": filename,
            ...
        }
    """
    return {"content_hash": compute_content_hash(content)}


# ── Duplicate result shape ────────────────────────────────────────────────

@dataclass
class DuplicateMatch:
    """Structured 409 detail. Serializable to JSON via ``as_detail()``."""
    matched_by: str           # "filename" or "content_hash"
    existing_filename: str
    added_at: str | None      # ISO timestamp if known
    hint: str                 # actionable user message

    def as_detail(self) -> dict[str, Any]:
        return {
            "error": "duplicate",
            **asdict(self),
        }


# ── One upload at a time ──────────────────────────────────────────────────

_T = TypeVar("_T")
# One for each library that takes uploads, so none of them waits for a thread.
_WRITERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kb-write")


async def in_turn(
    library: str, work: Callable[..., Coroutine[Any, Any, _T]], *args: Any, **kwargs: Any,
) -> _T:
    """Do ``work`` in the library's ``library_store.text_turn``, which the queue
    pollers and re-reading a folder take too. Waits without blocking others.

    A request that is cancelled while it waits does nothing. Once begun, the
    work is finished: a thread that is storing a text cannot be stopped, and
    must not go on in the turn of the next one. So it has an event loop of its
    own, which goes on when the request, or the whole gateway, is stopped.
    """
    from app.memory.library_store import text_turn

    turn = text_turn(library)
    # Asked for again and again, not waited for in a thread: that thread would
    # still take the turn after its request was cancelled, and never return it.
    while not turn.acquire(blocking=False):
        await asyncio.sleep(0.05)

    context = contextvars.copy_context()
    try:
        done = _WRITERS.submit(
            context.run, lambda: asyncio.run(work(*args, **kwargs)))
    except BaseException:     # the program is ending
        turn.release()
        raise
    done.add_done_callback(lambda _: turn.release())
    return await asyncio.wrap_future(done)


_READERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kb-read-again")


async def read_again(work: Callable[..., _T], *args: Any) -> _T:
    """Read a folder again with ``work``, which waits for its turn for each text.

    It waits in threads of its own. In the usual ones, enough of them waiting
    would leave none for the upload whose turn it is.
    """
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        _READERS, lambda: context.run(work, *args))


# ── Duplicate lookup ──────────────────────────────────────────────────────

def _labels_of_one(collection: Any, kb: str, where: dict) -> dict | None:
    """The labels of a passage that matches ``where``. None if there is none."""
    if kb:
        from app.memory.library_store import matching_rows
        rows = matching_rows(kb, collection, where)
        return next((labels for _, labels in rows.values()), None)
    found = collection.get(where=where, limit=1, include=["metadatas"])
    return (found["metadatas"][0] or {}) if found.get("metadatas") else None


def find_duplicate(
    *,
    new_content: bytes,
    new_filename: str,
    existing_files_dir: Path | None = None,
    collection: Any = None,
    filename_meta_key: str = "source_file",
    kb: str = "",
) -> DuplicateMatch | None:
    """Look for an existing document that matches the upload.

    Args:
        new_content: bytes of the upload (used to compute hash + compare
            against existing file bodies).
        new_filename: sanitized destination filename (used for the
            filename-collision check).
        existing_files_dir: optional Path to the directory the KB stores
            its files in (philosophy/episteme/fiction). When set, we
            do a fast filesystem-level filename + content check.
        collection: optional ChromaDB Collection (any KB that doesn't
            keep files on disk, like the main /kb/upload path which
            uses a tmpfile + ingest).
        filename_meta_key: which metadata key holds the source filename
            in this collection's chunks. KB store uses "source",
            most others use "source_file".
        kb: the library that the collection belongs to. With it, the documents
            are those that there are once the library has what a worker process
            has changed.

    Returns a DuplicateMatch when an existing copy is found, else None.
    Errors during lookup are caught and treated as "no duplicate" —
    we never block an upload because the dedup check itself failed.
    """
    if not new_filename or not new_content:
        return None
    new_hash = compute_content_hash(new_content)

    # ── Layer 1: filesystem-level filename check ─────────────────
    if existing_files_dir is not None:
        try:
            existing_path = existing_files_dir / new_filename
            if existing_path.exists():
                try:
                    existing_hash = compute_content_hash(existing_path.read_bytes())
                    matched_by = "content_hash" if existing_hash == new_hash else "filename"
                except Exception:
                    matched_by = "filename"
                added_at = None
                try:
                    added_at = datetime.fromtimestamp(
                        existing_path.stat().st_mtime, tz=timezone.utc,
                    ).isoformat()
                except Exception:
                    pass
                return DuplicateMatch(
                    matched_by=matched_by,
                    existing_filename=new_filename,
                    added_at=added_at,
                    hint="A document with this name already exists. "
                         "Re-upload with overwrite=true to replace, or "
                         "rename the file first.",
                )
        except Exception as exc:
            logger.debug("dedup: filesystem check failed: %s", exc)

    # ── Layer 2: ChromaDB metadata check ──────────────────────────
    if collection is not None:
        try:
            # Filename match — first lookup
            m = _labels_of_one(collection, kb, {filename_meta_key: new_filename})
            if m is not None:
                return DuplicateMatch(
                    matched_by="filename",
                    existing_filename=str(m.get(filename_meta_key, new_filename)),
                    added_at=(
                        m.get("ingested_at")
                        or m.get("created_at")
                        or m.get("added_at")
                    ),
                    hint="A document with this name is already in the "
                         "knowledge base. Re-upload with overwrite=true "
                         "to replace, or rename the file first.",
                )
        except Exception as exc:
            logger.debug("dedup: collection filename lookup failed: %s", exc)

        try:
            # Content-hash match — catches renames (only works for
            # documents ingested after this module landed; older
            # chunks don't have content_hash in metadata).
            m = _labels_of_one(collection, kb, {"content_hash": new_hash})
            if m is not None:
                return DuplicateMatch(
                    matched_by="content_hash",
                    existing_filename=str(
                        m.get(filename_meta_key) or m.get("source") or "(renamed)"
                    ),
                    added_at=(
                        m.get("ingested_at")
                        or m.get("created_at")
                        or m.get("added_at")
                    ),
                    hint="The same content (different filename) is "
                         "already in the knowledge base. Re-upload "
                         "with overwrite=true to replace, or use the "
                         "existing copy.",
                )
        except Exception as exc:
            logger.debug("dedup: collection hash lookup failed: %s", exc)

    return None
