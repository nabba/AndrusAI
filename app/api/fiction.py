"""
Fiction Inspiration — FastAPI Routes
======================================
Dashboard endpoints for uploading fiction texts (up to 20MB).
Uses direct HTTP upload instead of Firestore queue for large files.

Mounted in main.py as: app.include_router(fiction_router)
"""

import asyncio
import logging
import re
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile

logger = logging.getLogger(__name__)

fiction_router = APIRouter(prefix="/fiction", tags=["fiction"])

FICTION_LIBRARY_DIR = Path("/app/workspace/fiction_library")
FICTION_TEXTS_DIR = FICTION_LIBRARY_DIR / "texts"
MAX_UPLOAD_SIZE = 20 * 1024 * 1024  # 20 MB


def _ensure_dirs():
    FICTION_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    FICTION_TEXTS_DIR.mkdir(parents=True, exist_ok=True)


def _ingest_times(col: Any, filename: str) -> dict[str, str]:
    """When each stored passage of a file was taken in, by passage id."""
    found = col.get(where={"source_file": filename}, include=["metadatas"])
    return {
        doc_id: (labels or {}).get("ingested_at", "")
        for doc_id, labels in zip(found["ids"], found["metadatas"])
    }


def _drop_replaced(col: Any, filename: str, before: dict[str, str]) -> None:
    """Delete the passages of a replaced file that the new text did not renew.

    Passage ids come from the title and position, so the new text has usually
    overwritten some of the old passages. Those have a new time.
    """
    from app.memory.library_store import delete_passages

    now = _ingest_times(col, filename)
    # Fiction is a collection of the main memory store.
    delete_passages("memory", col, [
        doc_id for doc_id, taken_in in before.items() if now.get(doc_id) == taken_in
    ])


def _book_files(filename: str) -> list[Path]:
    """Where a book's file can be: uploads from the queue used to go elsewhere."""
    name = Path(filename).name
    return [FICTION_TEXTS_DIR / name, FICTION_LIBRARY_DIR / name]


def save_book(text: str, filename: str, replaces: str | None = None) -> int:
    """Store a book's passages and then its file. Call it in ``text_turn``.

    An earlier version, and the book in the file ``replaces`` if given, goes
    once the new text is stored. Raises ``NothingToStore`` if there is no
    passage to store.
    """
    from app.fiction_inspiration import _get_collection, ingest_book
    from app.memory.library_store import NothingToStore, note_stored

    col = _get_collection()
    before = {name: _ingest_times(col, name) for name in {filename, replaces or filename}}

    # Taken in from a draft. It becomes the file in the library only once it is
    # stored: a failed upload must not replace the old file. The draft is on the
    # same disk, so that it only needs a new name then.
    _ensure_dirs()
    with tempfile.TemporaryDirectory(
            prefix=".fiction_upload_", dir=FICTION_LIBRARY_DIR.parent) as folder:
        draft = Path(folder) / filename
        draft.write_text(text, encoding="utf-8")
        chunks = ingest_book(draft, False).get("ingested", 0)
        if not chunks:
            raise NothingToStore
        # Moved, not written again: ingest_book adds what it found out about
        # the book to the file.
        saved = FICTION_TEXTS_DIR / filename
        draft.replace(saved)

    for name, passages in before.items():
        _drop_replaced(col, name, passages)
        for file in _book_files(name):
            if file != saved:
                file.unlink(missing_ok=True)
    # ingest_book does not write to the ledger, and an overwritten passage is
    # there with its old text.
    note_stored("memory", col, {"source_file": filename})
    return chunks


def remove_book(filename: str) -> int:
    """Remove a book's passages and then its file. Call it in ``text_turn``."""
    from app.fiction_inspiration import _get_collection
    from app.memory.library_store import delete_passages, matching_ids

    col = _get_collection()
    removed = delete_passages("memory", col, matching_ids("memory", col, {"source_file": filename}))
    # A file left behind would bring the book back when the folder is read again.
    for file in _book_files(filename):
        file.unlink(missing_ok=True)
    return removed


@fiction_router.post("/upload")
async def upload_fiction_text(
    file: UploadFile = File(...),
    author: str = Form(""),
    title: str = Form(""),
    theme: str = Form(""),
    # Must be Form() — a bare bool is treated as a query param so the
    # multipart "overwrite=true" body field would be silently dropped.
    overwrite: bool = Form(False),
):
    """Upload a .md/.txt fiction file (up to 20MB) into the fiction library.

    Refuses duplicates by default — pass ``overwrite=true`` to replace.
    """
    _ensure_dirs()

    filename = file.filename or "upload.md"
    ext = Path(filename).suffix.lower()
    if ext not in (".md", ".txt"):
        raise HTTPException(400, f"Only .md and .txt files are supported, got {ext}")

    safe_name = re.sub(r"[^\w\-.]", "_", filename)

    content = await file.read()
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(413, f"File too large ({len(content)} bytes). Max {MAX_UPLOAD_SIZE // (1024*1024)}MB.")
    if not content.strip():
        raise HTTPException(400, "File is empty.")

    from app.api.kb_dedup import in_turn
    return await in_turn("fiction", _store_upload,
                         safe_name, content, author, title, theme, overwrite)


async def _store_upload(
    safe_name: str, content: bytes, author: str, title: str, theme: str,
    overwrite: bool,
) -> dict[str, Any]:
    """Store one book and then its file. Call it ``in_turn``."""
    # ── Duplicate check (2026-04-26) ─────────────────────────────────
    from app.api.kb_dedup import find_duplicate
    try:
        from app.fiction_inspiration import _get_collection
        col = await asyncio.to_thread(_get_collection)
    except Exception:
        col = None
    # First where uploads from the queue used to go. One that was not taken in
    # is only there, and storing the new book deletes it.
    dup = await asyncio.to_thread(
        find_duplicate,
        new_content=content,
        new_filename=safe_name,
        existing_files_dir=FICTION_LIBRARY_DIR,
    ) or await asyncio.to_thread(
        find_duplicate,
        new_content=content,
        new_filename=safe_name,
        existing_files_dir=FICTION_TEXTS_DIR,
        collection=col,
        filename_meta_key="source_file",
        kb="memory",
    )
    if dup and not overwrite:
        raise HTTPException(status_code=409, detail=dup.as_detail())
    text = content.decode("utf-8", errors="replace")

    # Prepend frontmatter if metadata provided and not already present
    if not text.startswith("---") and (author or title or theme):
        fm_lines = ["---"]
        if author:
            fm_lines.append(f"author: {author}")
        if title:
            fm_lines.append(f"title: {title}")
        if theme:
            fm_lines.append(f"themes: [{theme}]")
        fm_lines.append("source_type: fiction")
        fm_lines.append("epistemic_status: imaginary")
        fm_lines.append("---")
        text = "\n".join(fm_lines) + "\n\n" + text

    from app.memory.library_store import NothingToStore
    try:
        chunks = await asyncio.to_thread(
            save_book, text, safe_name, dup.existing_filename if dup else None)
    except NothingToStore as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error(f"Fiction ingestion failed for {safe_name}: {e}")
        raise HTTPException(500, f"Ingestion failed: {str(e)[:200]}")

    # Report status to dashboard
    try:
        from app.fiction_inspiration import _report_fiction_status
        await asyncio.to_thread(_report_fiction_status)
    except Exception:
        pass

    return {
        "status": "ok",
        "filename": safe_name,
        "chunks_created": chunks,
        "characters": len(text),
    }


@fiction_router.get("/documents")
async def fiction_documents():
    """Return per-book document list with author, themes, chunks, and
    added_at — normalized to the dashboard's unified shape.

    Aggregates ChromaDB chunks by ``source_file``; each book contributes
    one row carrying its title, author, themes (parsed from the JSON
    string we store), ingestion timestamp, and chunk count.
    """
    import asyncio as _asyncio
    import json as _json
    from app.fiction_inspiration import _get_collection
    try:
        col = await _asyncio.to_thread(_get_collection)
        # Pull metadatas in one pass; for very large libraries (>50k chunks)
        # the orchestrator's chunked-paginate path could be plugged in later.
        data = await _asyncio.to_thread(
            col.get, include=["metadatas"], limit=20_000,
        )
        metas = data.get("metadatas") or []
        by_source: dict[str, dict] = {}
        for m in metas:
            sf = m.get("source_file") or m.get("source") or "unknown"
            if sf not in by_source:
                themes_raw = m.get("themes") or "[]"
                if isinstance(themes_raw, str):
                    try:
                        themes = _json.loads(themes_raw)
                    except Exception:
                        themes = []
                else:
                    themes = list(themes_raw)
                by_source[sf] = {
                    "id": sf,
                    "title": m.get("book_title") or sf,
                    "author": m.get("author") or "Unknown",
                    "themes": [str(t) for t in themes][:8],
                    "genre": m.get("genre"),
                    "chunks": 0,
                    "added_at": m.get("ingested_at"),
                    "source": sf,
                }
            by_source[sf]["chunks"] += 1
        rows = sorted(by_source.values(), key=lambda r: r["title"].lower())
        return {"documents": rows, "total": len(rows)}
    except Exception as e:
        raise HTTPException(500, str(e)[:200])


@fiction_router.get("/status")
@fiction_router.get("/stats")  # alias — frontend symmetry with episteme/aesthetics/tensions
async def fiction_status():
    """Return fiction library statistics.

    Both ``/status`` and ``/stats`` resolve here so the React dashboard
    can use either name. Returns ``total_chunks`` and ``total_documents``
    so the UI's chunk-count and doc-count badges both populate.
    """
    try:
        from app.fiction_inspiration import _get_collection
        col = _get_collection()
        count = col.count()
        # Approximate document count from collection metadata if available;
        # fall back to chunk count as a worst-case overestimate that's
        # still useful as a "stuff is here" signal.
        try:
            meta = col.get(include=["metadatas"], limit=10000)
            docs = {m.get("source") for m in (meta.get("metadatas") or []) if m}
            doc_count = len(docs) or 0
        except Exception:
            doc_count = 0
        return {
            "status": "ok",
            "total_chunks": count,
            "total_documents": doc_count,
            "collection_name": "fiction_inspiration",
        }
    except Exception as e:
        raise HTTPException(500, str(e)[:200])


@fiction_router.post("/reingest")
async def reingest_fiction():
    """Re-ingest all fiction books."""
    try:
        from app.api.kb_dedup import read_again
        from app.fiction_inspiration import ingest_library
        result = await read_again(ingest_library)
        return {"status": "ok", **result}
    except Exception as e:
        raise HTTPException(500, str(e)[:200])
