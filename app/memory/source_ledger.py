"""
source_ledger.py — Per-KB append-only canonical source of truth for chromadb.

PROGRAM §56 (2026-05-17) — 10-year resiliency mechanism. Built on top
of §55 (which closed the dual-writer corruption); §56 is the layer
that guarantees **every chromadb KB is reconstructable** from a plain
JSONL file even if the chromadb files are lost entirely.

The big idea
============

ChromaDB stores two things on disk:

  * ``chroma.sqlite3``    — collection metadata + document text + the
                            doc_id index (recoverable, but format-
                            specific and version-coupled).
  * ``<uuid>/``           — HNSW segment files holding the actual
                            embedding vectors (binary, opaque).

Both are **derived** from the input text + the current embedding
model. If we keep an append-only log of every ``(collection, doc_id,
text, metadata)`` tuple ever stored, we can rebuild both from scratch
at any time:

  1. Read the ledger
  2. Re-embed each row with the *current* embedding model
  3. ``col.upsert(ids=..., documents=..., embeddings=..., metadatas=...)``
  4. Done — KB is identical (modulo embedding-model drift, which is
     exactly what we want when models rotate)

This makes the SQLite + HNSW files purely cacheable. Lose them, lose
nothing. Quarantine on corruption (§55) is now a no-impact event:
the integrity layer detects damage, the replay layer reads the
ledger, the KB is reconstructed.

Storage layout
==============

One JSONL file per KB at ``workspace/<kb>/.source_ledger.jsonl``.

Each line is a JSON object with the schema::

    {
      "ts":         1747512345.123,        # epoch seconds, write order
      "collection": "beliefs",             # logical collection within the KB
      "doc_id":     "uuid-string",         # the chromadb id; replay-idempotent
      "text":       "...",                 # the indexed text (verbatim)
      "metadata":   {...},                 # what was passed to col.add
      "prev_hash":  "<64-hex>",            # hash of the prior row; genesis = "0"*64
      "hash":       "<64-hex>"             # sha256 of prev_hash + canonical(payload)
    }

Hash chaining
-------------

The hash field is ``sha256(prev_hash + canonical_json(row_without_hash_fields))``.
"Canonical" = ``json.dumps(..., sort_keys=True, separators=(",", ":"))``
so the bytes are deterministic regardless of insertion order in the
dict. The chain is verifiable: walk forward, recompute, compare. Any
mismatch indicates tampering or bit-rot.

This matches the existing project pattern (audit.log,
coding-session audit, change-request audit, continuity_ledger are
all hash-chained JSONL).

Off-host destinations
=====================

The ledger is automatically replicated by Q17.1's warm-spare manifest
(which already covers ``workspace/``). PROGRAM §56 adds two more
optional destinations: S3 + Google Drive (see
``app/memory/source_ledger_offhost/``). Both off by default; turn on
when operator wires credentials.

Failure modes
=============

Every public function is failure-isolated. If the ledger write fails
during a chromadb store, the chromadb write still succeeds — the
ledger is best-effort. The next bootstrap pass will catch the gap
because the doc_id exists in chromadb but not in the ledger.

Replay is idempotent on doc_id, so re-running it many times is safe.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from operator import ge, gt, le, lt
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)


# ── Constants ────────────────────────────────────────────────────────────


LEDGER_FILENAME = ".source_ledger.jsonl"
APPEND_LOCK_FILENAME = ".source_ledger.append.lock"
GENESIS_HASH = "0" * 64
_REPLAY_BATCH = 32  # rows per chromadb upsert call during replay

# Collections of the main memory that their owners create to be searched by
# cosine. The ledger does not say so, and a rebuild has to.
_COSINE_IN_MEMORY = frozenset({
    "consolidation_proposals", "fiction_inspiration", "learning_gaps",
    "literature_inspiration", "meta_agent_recipes", "result_cache",
    "self_knowledge", "self_ref_exemplars", "skill_records", "tool_registry",
    "trajectory_index",
})


def collection_options(
    kb_name: str, collection: str, first_labels: Optional[dict] = None,
) -> dict:
    """Options to create a collection again with, so that it is searched as
    before. Without the cosine distance relevant passages score too low.

    ``first_labels`` are the labels of its first passage. The memory of a
    single agent or task has no fixed name, and is by cosine if the memory
    platform started it. That labels what it stores.
    """
    from app.memory.library_store import COSINE

    by_cosine = (kb_name != "memory" or collection in _COSINE_IN_MEMORY
                 or "memory_space" in (first_labels or {}))
    return {"metadata": dict(COSINE)} if by_cosine else {}


# ── Per-KB append serialization ──────────────────────────────────────────
#
# The hash chain has a read-then-write window in _append_op:
#
#   prev = _last_hash(path)        # read tail
#   payload = {..., "prev_hash": prev}
#   _safe_append(path, line)       # write new tail
#
# Without serialization, two concurrent callers can both read the same
# prev and both append rows that claim it as their predecessor. The
# second row's prev_hash linkage is then mathematically broken; the
# next verify_chain pass surfaces it as prev_hash_mismatch.
#
# The lock covers two writer populations:
#
#   * In-process threads — threading.Lock per KB (created lazily). Cheap
#     and covers the common case of two chromadb hooks racing inside
#     the gateway.
#
#   * Other processes — POSIX fcntl.flock on a sidecar file
#     ``.source_ledger.append.lock``. Covers external operator tools
#     (e.g. a re-stitch utility running outside the gateway). The
#     gateway and the external tool share the same sidecar lock and
#     serialize against each other.
#
# Failure-open: if fcntl is unavailable (Windows / restricted env) or
# the sidecar can't be opened, the thread lock is the only protection.
# The chain is still consistent within a single process, which covers
# the failure that triggered this fix.


_KB_APPEND_LOCKS: dict[str, "threading.RLock"] = {}
_KB_APPEND_LOCKS_GUARD = threading.Lock()


def _get_kb_lock(kb_name: str) -> "threading.RLock":
    """Return the per-KB threading lock, creating it on first use.

    RLock (reentrant) rather than Lock — compaction holds this lock
    across its final tail-stabilization pass, and the in-process
    test harness patches ``_fold_ledger_from`` to inject appends.
    With a non-reentrant lock those inner appends self-deadlock.
    Production code never nests an append inside compaction; RLock
    is paid only as the defense against unexpected nesting.
    fcntl.flock is already process-level reentrant, so the cross-
    process tier needs no change."""
    with _KB_APPEND_LOCKS_GUARD:
        lock = _KB_APPEND_LOCKS.get(kb_name)
        if lock is None:
            lock = threading.RLock()
            _KB_APPEND_LOCKS[kb_name] = lock
        return lock


@contextlib.contextmanager
def _append_lock(kb_name: str, path: Path) -> Iterator[None]:
    """Serialize the read-prev → append sequence on the hash-chained ledger.

    See module-level comment for the failure mode this prevents.
    External tools that rewrite the ledger (e.g. re-stitch utilities)
    must acquire the same flock — open ``<ledger_dir>/.source_ledger.append.lock``
    and call ``fcntl.flock(fd, LOCK_EX)`` for the duration of the
    rewrite.

    Reentrant: an outer hold may legitimately wrap inner appends (e.g.
    compaction's final tail-stab + atomic-rename block).
    """
    with one_at_a_time(_get_kb_lock(kb_name), path.parent / APPEND_LOCK_FILENAME,
                       or_refuse=False):
        yield


@contextlib.contextmanager
def one_at_a_time(
    thread_lock: "threading.RLock", lock_path: Path, *, or_refuse: bool,
) -> Iterator[None]:
    """Hold ``thread_lock``, and ``lock_path`` against other processes.

    If other processes would not see it, raises OSError with ``or_refuse``,
    unless that is so on this file system for good. Goes on without it.

    The RLock handles thread-level recursion; the fcntl flock is acquired ONLY
    on the outermost frame because flock(2) on the same file via
    different open() calls within the same process treats those as
    independent locks and would self-deadlock.
    """
    # Check before acquire: if this thread already owns the RLock,
    # we're a nested call and the flock is already held one frame up.
    already_held = False
    is_owned = getattr(thread_lock, "_is_owned", None)
    if callable(is_owned):
        try:
            already_held = bool(is_owned())
        except Exception:
            already_held = False
    thread_lock.acquire()
    flock_handle = None
    try:
        if not already_held:
            try:
                import fcntl  # POSIX-only
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                flock_handle = lock_path.open("w")
                fcntl.flock(flock_handle.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError) as exc:
                if flock_handle is not None:
                    try:
                        flock_handle.close()
                    except Exception:
                        pass
                    flock_handle = None
                from app.memory.library_store import NO_LOCKS
                if or_refuse and getattr(exc, "errno", None) not in NO_LOCKS:
                    raise
        yield
    finally:
        if flock_handle is not None:
            try:
                import fcntl
                fcntl.flock(flock_handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                flock_handle.close()
            except Exception:
                pass
        thread_lock.release()


def _workspace_root() -> Path:
    try:
        from app.paths import WORKSPACE_ROOT  # type: ignore
        return Path(WORKSPACE_ROOT)
    except Exception:
        return Path("/app/workspace")


def ledger_path(kb_name: str) -> Path:
    """Where the ledger lives for a given KB."""
    return _workspace_root() / kb_name / LEDGER_FILENAME


# ── Hashing ──────────────────────────────────────────────────────────────


def _canonical_json(payload: dict) -> str:
    """Deterministic JSON encoding — the same Python dict must produce
    the same bytes regardless of insertion order."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_hash(prev_hash: str, payload: dict) -> str:
    """Hash chain link: sha256(prev_hash + canonical_json(payload))."""
    h = hashlib.sha256()
    h.update(prev_hash.encode("utf-8"))
    h.update(_canonical_json(payload).encode("utf-8"))
    return h.hexdigest()


# ── Row dataclass ────────────────────────────────────────────────────────


# Ledger operation types. Rows without an ``op`` field (pre-§56-iter-2
# data) default to ``add`` — the only operation the original schema
# supported. ``update`` carries new text and/or new metadata; ``delete``
# is a tombstone with no text/metadata.
OP_ADD = "add"
OP_UPDATE = "update"
OP_DELETE = "delete"
_VALID_OPS = (OP_ADD, OP_UPDATE, OP_DELETE)

# §56 iter-3 (2026-05-17) — sentinel that distinguishes "update did
# not touch metadata" from "update cleared metadata to {}". When the
# caller of ``append_update`` passes ``new_metadata=None``, the ledger
# stores this sentinel as the metadata dict; replay/compaction detect
# it and preserve the prior metadata instead of overwriting with empty.
# Using a key with a project-namespaced prefix so it never collides
# with operator-provided metadata.
_META_NO_CHANGE_SENTINEL = {"__sl_no_change__": True}


def _is_no_change_sentinel(meta: Optional[dict]) -> bool:
    """Return True iff ``meta`` is the no-change sentinel.

    Strict equality check (length 1 + the one expected key with True
    value). Avoids matching operator metadata that happens to contain
    the sentinel key alongside others.
    """
    return (
        isinstance(meta, dict)
        and len(meta) == 1
        and meta.get("__sl_no_change__") is True
    )


@dataclass
class LedgerRow:
    ts: float
    collection: str
    doc_id: str
    text: str
    metadata: dict
    prev_hash: str
    hash: str
    op: str = OP_ADD  # backward compat — pre-tombstone rows are adds

    @classmethod
    def from_json(cls, line: str) -> "LedgerRow":
        d = json.loads(line)
        return cls(
            ts=float(d["ts"]),
            collection=str(d["collection"]),
            doc_id=str(d["doc_id"]),
            text=str(d.get("text") or ""),
            metadata=dict(d.get("metadata") or {}),
            prev_hash=str(d.get("prev_hash") or GENESIS_HASH),
            hash=str(d.get("hash") or ""),
            op=str(d.get("op") or OP_ADD),
        )

    def to_dict(self) -> dict:
        return {
            "ts": self.ts,
            "op": self.op,
            "collection": self.collection,
            "doc_id": self.doc_id,
            "text": self.text,
            "metadata": self.metadata,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }

    @property
    def payload_for_hash(self) -> dict:
        """The hashed payload excludes the hash itself (chicken/egg) but
        includes everything else including prev_hash — that's how the
        chain stays tamper-evident at every link.

        For backward compatibility, pre-tombstone rows (``op=="add"``
        when ``op`` wasn't in the original JSON) must hash identically
        to the original schema — we omit ``op`` from the hashed payload
        when it's the default. Only update/delete rows include it.
        """
        payload = {
            "ts": self.ts,
            "collection": self.collection,
            "doc_id": self.doc_id,
            "text": self.text,
            "metadata": self.metadata,
            "prev_hash": self.prev_hash,
        }
        if self.op != OP_ADD:
            payload["op"] = self.op
        return payload


# ── Append ───────────────────────────────────────────────────────────────


def _last_hash(path: Path) -> str:
    """Read the last line of the ledger and return its hash. Returns
    GENESIS_HASH if the file is missing or empty.

    We seek to the end and walk backward 4 KB at a time looking for a
    newline. Most ledgers are small (<10 MB) so a full read is also
    cheap — we choose the seek strategy because it's O(1) regardless
    of ledger size, which is important for long-term operation.
    """
    if not path.exists() or path.stat().st_size == 0:
        return GENESIS_HASH
    try:
        size = path.stat().st_size
        chunk = min(4096, size)
        with path.open("rb") as f:
            f.seek(max(0, size - chunk))
            tail = f.read().decode("utf-8", errors="replace")
        # Find the last non-empty line in tail. If the ledger is larger
        # than chunk and the last line isn't contained in it, we walk
        # back more — rare path; small files just succeed first try.
        lines = [ln for ln in tail.split("\n") if ln.strip()]
        if not lines:
            return GENESIS_HASH
        last = lines[-1]
        try:
            return str(json.loads(last).get("hash") or GENESIS_HASH)
        except Exception:
            # Truncated last line — read the whole file.
            pass
        with path.open("r") as f:
            for line in f:
                pass
            try:
                return str(json.loads(line).get("hash") or GENESIS_HASH)
            except Exception:
                return GENESIS_HASH
    except Exception:
        logger.debug("source_ledger: _last_hash failed for %s", path, exc_info=True)
        return GENESIS_HASH


def _safe_append(path: Path, line: str) -> None:
    """Append one or more lines. Falls back from app.safe_io.safe_append
    (fsync, free-space check) to plain Python open(..., 'a') if that fails
    (tests / stripped builds).

    Call it under ``_append_lock``: what a failed attempt has written is cut
    off again. Half a line would spoil the next row too."""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = path.stat().st_size if path.exists() else 0
    try:
        from app.safe_io import safe_append  # type: ignore
        safe_append(path, line)
        return
    except Exception:
        _cut_back(path, size)
    try:
        with path.open("a", encoding="utf-8") as f:
            if not line.endswith("\n"):
                line = line + "\n"
            f.write(line)
    except Exception:
        _cut_back(path, size)
        raise


def _cut_back(path: Path, size: int) -> None:
    if path.exists() and path.stat().st_size > size:
        os.truncate(path, size)


def _append_op(kb_name: str, op: str, collection: str, doc_id: str,
               text: str = "", metadata: Optional[dict] = None,
               ts: Optional[float] = None) -> Optional[LedgerRow]:
    """Append one row. See ``_append_rows``. None if it could not be written."""
    rows = _append_rows(kb_name, op, collection, [(doc_id, text, metadata)], ts)
    return rows[0] if rows else None


def _append_rows(kb_name: str, op: str, collection: str,
                 documents: list[tuple[str, str, Optional[dict]]],
                 ts: Optional[float] = None) -> list[LedgerRow]:
    """Generic op-append for ``(doc_id, text, metadata)`` of one or more
    documents: all of them, or none. Hash chain stays valid across all three
    op types because the ``op`` field is part of the hashed payload for
    non-add operations.

    Failure-isolated: any error is logged and the function returns
    an empty list — callers must not be impacted by ledger I/O failures.
    """
    if op not in _VALID_OPS:
        logger.warning("source_ledger: invalid op %s for kb=%s", op, kb_name)
        return []
    try:
        path = ledger_path(kb_name)
        rows: list[LedgerRow] = []
        with _append_lock(kb_name, path):
            prev = _last_hash(path)
            for doc_id, text, metadata in documents:
                row = LedgerRow(
                    ts=float(ts) if ts is not None else time.time(),
                    collection=collection, doc_id=doc_id, text=text,
                    metadata=dict(metadata or {}), prev_hash=prev, hash="", op=op,
                )
                row.hash = prev = _compute_hash(prev, row.payload_for_hash)
                rows.append(row)
            if rows:
                _safe_append(path, "".join(
                    _canonical_json(row.to_dict()) + "\n" for row in rows))
        return rows
    except Exception:
        logger.debug(
            "source_ledger: append failed kb=%s op=%s collection=%s",
            kb_name, op, collection, exc_info=True,
        )
        return []


def append_row(kb_name: str, collection: str, doc_id: str, text: str,
               metadata: Optional[dict] = None, ts: Optional[float] = None) -> Optional[LedgerRow]:
    """Append an ``add`` row to the KB's ledger. Default for every
    chromadb store call. Hash-chained from the last row on disk.
    """
    return _append_op(
        kb_name, OP_ADD, collection, doc_id, text, metadata, ts,
    )


def append_update(kb_name: str, collection: str, doc_id: str,
                  new_text: Optional[str] = None,
                  new_metadata: Optional[dict] = None,
                  ts: Optional[float] = None) -> Optional[LedgerRow]:
    """Append an ``update`` row. ``new_text`` and ``new_metadata`` are
    independent — pass only the one being changed.

    Metadata semantics (iter-3, 2026-05-17):
      * ``new_metadata=None``  → ledger stores no-change sentinel;
                                   replay preserves prior metadata.
      * ``new_metadata={}``    → ledger stores ``{}``; replay CLEARS
                                   metadata to empty on the rebuild.
      * ``new_metadata={...}`` → ledger stores the dict; replay uses it
                                   as the new metadata (overwriting).

    Text semantics (unchanged): ``new_text=None`` and ``new_text=""``
    both mean "no text change" — replay uses ``new_text or last_text``.
    Empty string for text isn't a meaningful chromadb-document value,
    so coalescing them is fine.
    """
    if new_metadata is None:
        meta_to_store = _META_NO_CHANGE_SENTINEL
    else:
        meta_to_store = new_metadata
    return _append_op(
        kb_name, OP_UPDATE, collection, doc_id,
        text=new_text or "",
        metadata=meta_to_store,
        ts=ts,
    )


def append_delete(kb_name: str, collection: str, doc_id: str,
                  ts: Optional[float] = None) -> Optional[LedgerRow]:
    """Append a ``delete`` tombstone. Replay treats this as terminal
    for ``(collection, doc_id)`` — the doc is dropped from the rebuilt
    KB even if earlier add/update rows exist for it.

    Text and metadata are intentionally empty: the doc is gone, there's
    nothing to preserve except the fact of deletion.
    """
    return _append_op(
        kb_name, OP_DELETE, collection, doc_id, text="", metadata={}, ts=ts,
    )


# ── Bulk-add hook (for KBs whose vectorstores call col.add directly) ─────


def hook_collection_add(kb_name: str, collection: str,
                       ids: list[str], documents: list[str],
                       metadatas: Optional[list[dict]] = None) -> int:
    """Mirror ``col.add(ids=..., documents=..., metadatas=...)`` into the
    ledger. Used by KB-specific vectorstores (episteme, experiential,
    philosophy) that bypass ``chromadb_manager.store``.

    Returns the number of rows appended: all that have a text, or 0.
    """
    metas = metadatas or []
    return len(_append_rows(kb_name, OP_ADD, collection, [
        (str(doc_id), text, metas[i] if i < len(metas) else None)
        for i, (doc_id, text) in enumerate(zip(ids, documents)) if text]))


def hook_collection_delete(kb_name: str, collection: str,
                           ids: list[str]) -> int:
    """Mirror ``col.delete(ids=[...])`` into the ledger as tombstones.

    Replay treats each tombstone as terminal for ``(collection, doc_id)``
    so deleted rows don't get resurrected on rebuild.

    All of them, or none and 0: the caller then deletes nothing, and a noted
    deletion would remove the document at the next rebuild all the same.
    """
    return len(_append_rows(
        kb_name, OP_DELETE, collection, [(str(doc_id), "", None) for doc_id in ids]))


def hook_collection_update(kb_name: str, collection: str,
                           ids: list[str],
                           documents: Optional[list[str]] = None,
                           metadatas: Optional[list[dict]] = None) -> int:
    """Mirror ``col.update(ids=..., documents=..., metadatas=...)``.

    Either ``documents`` or ``metadatas`` may be omitted/None — only
    the supplied facets are recorded. Replay folds updates over the
    last add/update per doc_id.

    All of them, or none and 0, as with deletions.
    """
    texts, metas = documents or [], metadatas or []
    rows = []
    for i, doc_id in enumerate(ids):
        labels = metas[i] if i < len(metas) else None
        rows.append((str(doc_id), (texts[i] if i < len(texts) else None) or "",
                     _META_NO_CHANGE_SENTINEL if labels is None else labels))
    return len(_append_rows(kb_name, OP_UPDATE, collection, rows))


# ── What a worker process has written ────────────────────────────────────
#
# A worker only writes to the ledger, and asks the gateway to replay it. If
# the gateway does not get to that, a full replay does not help: it deletes
# nothing. So the time of each write is kept in a small file until a replay
# from that time on has succeeded. The time is noted before the rows: rows that
# nothing brings in would be lost to compaction. Reading and writing the file
# takes the append lock, so whoever sees a time can also read its rows.


_WAITING_FILENAME = ".source_ledger.waiting.json"


@contextlib.contextmanager
def worker_write(kb_name: str) -> Iterator[float]:
    """Hold the ledger while a worker process writes rows, and note that the
    library does not have them yet. Gives the time to replay from. Raises
    before anything is written if that cannot be noted."""
    with _append_lock(kb_name, ledger_path(kb_name)):
        since = time.time() - 1.0
        _set_waiting(kb_name, [*waiting_writes(kb_name), since])
        yield since


def waiting_writes(kb_name: str) -> list[float]:
    """Since when the library may lack what a worker has written, per write.
    If that cannot be read: since the beginning."""
    path = ledger_path(kb_name).with_name(_WAITING_FILENAME)
    with _append_lock(kb_name, ledger_path(kb_name)):
        try:
            return [float(since) for since in json.loads(path.read_text())]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError):
            logger.error("source_ledger: cannot read %s", path, exc_info=True)
            return [0.0]


def writes_replayed(kb_name: str, since: list[float]) -> None:
    """These writes, from ``waiting_writes`` before the replay, are done."""
    with _append_lock(kb_name, ledger_path(kb_name)):
        try:
            _set_waiting(kb_name, [
                write for write in waiting_writes(kb_name) if write not in set(since)])
        except OSError:  # they are replayed once more
            logger.error("source_ledger: cannot update the waiting writes of %s",
                         kb_name, exc_info=True)


def _set_waiting(kb_name: str, writes: list[float]) -> None:
    """On the disk when this returns, so that no row gets there before it."""
    path = ledger_path(kb_name).with_name(_WAITING_FILENAME)
    if not writes:
        path.unlink(missing_ok=True)
        return
    draft = path.with_suffix(".tmp")
    with draft.open("w") as file:
        file.write(json.dumps(writes))
        file.flush()
        os.fsync(file.fileno())
    os.replace(draft, path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


# ── Read ─────────────────────────────────────────────────────────────────


def read_all(kb_name: str) -> Iterator[LedgerRow]:
    """Yield every row in the KB's ledger, in append order."""
    path = ledger_path(kb_name)
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    yield LedgerRow.from_json(raw)
                except Exception:
                    logger.debug(
                        "source_ledger: malformed row in %s — skipping",
                        path, exc_info=True,
                    )
                    continue
    except OSError:
        logger.debug("source_ledger: read_all failed for %s", path, exc_info=True)
        return


def read_since(kb_name: str, since_ts: float) -> Iterator[LedgerRow]:
    """Yield rows with ``ts > since_ts``. Linear scan; ledgers are
    append-only so the rows are already in time order — we just stream
    until ``ts`` rises above the cutoff and then yield the rest.

    The use case is incremental replay: ``since_ts`` is the latest
    timestamp the live KB already contains; this returns the missing
    suffix.
    """
    for row in read_all(kb_name):
        if row.ts > since_ts:
            yield row


def count_rows(kb_name: str) -> int:
    """Cheap row count (line count of the ledger)."""
    path = ledger_path(kb_name)
    if not path.exists():
        return 0
    try:
        with path.open("rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


# ── Verify ───────────────────────────────────────────────────────────────


@dataclass
class VerifyResult:
    ok: bool
    rows_seen: int = 0
    first_bad_row: int = -1
    first_bad_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "rows_seen": self.rows_seen,
            "first_bad_row": self.first_bad_row,
            "first_bad_reason": self.first_bad_reason,
        }


def verify_chain(kb_name: str) -> VerifyResult:
    """Walk the ledger and recompute every hash. Returns OK or the
    first violation. The hash chain detects:

      * Row tampering (any field changed → hash mismatch)
      * Insertion (prev_hash linkage broken)
      * Deletion (chain breaks at the deletion point)
      * Reordering (prev_hash references the wrong row)

    Always walks from genesis — the authoritative full-chain check
    used by drills, the dashboard's ``state_summary`` endpoint, and
    the ``audit_chain_check`` monitor. The daily daemon uses the
    cheaper ``verify_chain_incremental`` (see below).
    """
    prev = GENESIS_HASH
    for i, row in enumerate(read_all(kb_name)):
        if row.prev_hash != prev:
            return VerifyResult(
                ok=False, rows_seen=i, first_bad_row=i,
                first_bad_reason=f"prev_hash_mismatch: expected={prev[:8]} got={row.prev_hash[:8]}",
            )
        expected_hash = _compute_hash(prev, row.payload_for_hash)
        if row.hash != expected_hash:
            return VerifyResult(
                ok=False, rows_seen=i + 1, first_bad_row=i,
                first_bad_reason=f"hash_mismatch: expected={expected_hash[:8]} got={row.hash[:8]}",
            )
        prev = row.hash
    return VerifyResult(ok=True, rows_seen=_count_iter_from(kb_name))


# ── Incremental verify (B4, 2026-05-18) ──────────────────────────────────
#
# verify_chain() above walks from genesis on every call. The daily daemon
# pass on a 21 MB / 100k-row episteme ledger spent that cost every 24 h.
# verify_chain_incremental() persists a checkpoint of
# ``(rows_verified, hash_at_that_row, first_row_hash)`` per KB and on the
# next pass starts from ``rows_verified`` instead of genesis. Net effect:
# the chain is still fully verified over time (in chunks), CPU per pass is
# proportional to the appended tail rather than the lifetime ledger.
#
# Safety properties preserved:
#
#   * Chain math still walks every row eventually — incremental never
#     skips rows, only avoids re-walking already-verified prefix.
#   * ``first_row_hash`` is a sentinel: if it changes between passes
#     (compaction rewrote the chain with a fresh genesis), the checkpoint
#     is invalidated and the next pass walks from genesis again.
#   * Ledger truncation (live row count < checkpointed row count) →
#     reset to genesis walk.
#   * Checkpoint file corruption / missing → reset to genesis walk.
#   * Failure to write the checkpoint never blocks the verify — caller
#     just doesn't get the cheaper next-pass behavior.


def _verify_checkpoint_path(kb_name: str) -> Path:
    return ledger_path(kb_name).parent / ".source_ledger_verify_state.json"


def _read_verify_checkpoint(kb_name: str) -> Optional[dict]:
    path = _verify_checkpoint_path(kb_name)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_verify_checkpoint(
    kb_name: str, *, rows_verified: int, hash_at: str, first_row_hash: str,
) -> None:
    """Best-effort checkpoint write — failure never breaks verify."""
    payload = {
        "kb_name": kb_name,
        "rows_verified": int(rows_verified),
        "hash_at": hash_at,
        "first_row_hash": first_row_hash,
        "checkpointed_at": datetime.now(timezone.utc).isoformat(),
    }
    path = _verify_checkpoint_path(kb_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # Lose the cache hit, not the verify. Daemon recovers next pass.
        pass


def _first_row_hash(kb_name: str) -> Optional[str]:
    """Return the hash of row 0, used as a compaction-detection sentinel.

    Compaction rewrites the ledger with a new genesis chain, so row 0's
    hash changes. Comparing against the checkpoint's stored value lets
    us notice "this is a different ledger" without re-walking.
    """
    for row in read_all(kb_name):
        return row.hash
    return None


def verify_chain_incremental(kb_name: str) -> VerifyResult:
    """Like :func:`verify_chain`, but resumes from the last-verified row.

    First call walks from genesis (same as ``verify_chain``) and writes
    a checkpoint. Subsequent calls walk only the tail appended since
    the prior pass. Compaction invalidates the checkpoint
    automatically via the ``first_row_hash`` sentinel.

    Used by the daily ``source_ledger_daemon`` pass. The full
    ``verify_chain`` is still available for drills and operator-facing
    health checks.
    """
    checkpoint = _read_verify_checkpoint(kb_name)
    current_first_hash = _first_row_hash(kb_name)

    # Decide whether the checkpoint is still valid.
    use_checkpoint = (
        checkpoint is not None
        and current_first_hash is not None
        and checkpoint.get("first_row_hash") == current_first_hash
        and isinstance(checkpoint.get("rows_verified"), int)
        and isinstance(checkpoint.get("hash_at"), str)
        and checkpoint["rows_verified"] >= 0
        and checkpoint["hash_at"]
    )

    if use_checkpoint:
        start_idx = int(checkpoint["rows_verified"])
        prev = str(checkpoint["hash_at"])
    else:
        start_idx = 0
        prev = GENESIS_HASH

    last_hash = prev
    i = -1
    for i, row in enumerate(read_all(kb_name)):
        if i < start_idx:
            # Already verified in a prior pass — skip but track index
            # so a checkpoint pointing past EOF can be detected below.
            continue
        if row.prev_hash != prev:
            return VerifyResult(
                ok=False, rows_seen=i, first_bad_row=i,
                first_bad_reason=f"prev_hash_mismatch: expected={prev[:8]} got={row.prev_hash[:8]}",
            )
        expected_hash = _compute_hash(prev, row.payload_for_hash)
        if row.hash != expected_hash:
            return VerifyResult(
                ok=False, rows_seen=i + 1, first_bad_row=i,
                first_bad_reason=f"hash_mismatch: expected={expected_hash[:8]} got={row.hash[:8]}",
            )
        prev = row.hash
        last_hash = prev

    total_rows = i + 1
    # Checkpoint pointed past EOF (live ledger shrunk somehow — truncation
    # or corruption). Drop the stale checkpoint and re-walk from genesis
    # in-place so this pass returns the truthful row count + a fresh
    # checkpoint, rather than handing back numbers from the stale state.
    if use_checkpoint and total_rows < start_idx:
        try:
            _verify_checkpoint_path(kb_name).unlink(missing_ok=True)
        except OSError:
            pass
        prev = GENESIS_HASH
        last_hash = prev
        i = -1
        for i, row in enumerate(read_all(kb_name)):
            if row.prev_hash != prev:
                return VerifyResult(
                    ok=False, rows_seen=i, first_bad_row=i,
                    first_bad_reason=f"prev_hash_mismatch: expected={prev[:8]} got={row.prev_hash[:8]}",
                )
            expected_hash = _compute_hash(prev, row.payload_for_hash)
            if row.hash != expected_hash:
                return VerifyResult(
                    ok=False, rows_seen=i + 1, first_bad_row=i,
                    first_bad_reason=f"hash_mismatch: expected={expected_hash[:8]} got={row.hash[:8]}",
                )
            prev = row.hash
            last_hash = prev
        total_rows = i + 1

    if current_first_hash is not None and total_rows > 0:
        _write_verify_checkpoint(
            kb_name,
            rows_verified=total_rows,
            hash_at=last_hash,
            first_row_hash=current_first_hash,
        )
    return VerifyResult(ok=True, rows_seen=total_rows)


def _count_iter_from(kb_name: str) -> int:
    """Re-iterate to get the count; we already did one pass in
    verify_chain so this is the second pass. Cheap (small ledgers)."""
    return count_rows(kb_name)


# ── Replay ───────────────────────────────────────────────────────────────


@dataclass
class ReplayResult:
    ok: bool
    kb_name: str
    rows_seen: int = 0
    rows_upserted: int = 0
    rows_deleted: int = 0
    rows_skipped: int = 0
    # Documents that an error kept from being stored or deleted.
    rows_failed: int = 0
    collections_seen: list[str] = field(default_factory=list)
    error: str = ""
    duration_s: float = 0.0
    # 2026-05-19 incident pattern. chromadb 1.5.x in-process clients can wedge
    # under load (boot-burst saturation, async-loop starvation) so that every
    # ``client.get_or_create_collection(...)`` raises SQLite error 26 ("file
    # is not a database") even though the on-disk file is healthy. Cached
    # collection objects keep working. Counted here so the daemon can route
    # the alert to "restart the gateway" instead of "replayed successfully".
    client_wedged_errors: int = 0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "kb_name": self.kb_name,
            "rows_seen": self.rows_seen,
            "rows_upserted": self.rows_upserted,
            "rows_deleted": self.rows_deleted,
            "rows_skipped": self.rows_skipped,
            "rows_failed": self.rows_failed,
            "collections_seen": self.collections_seen,
            "error": self.error,
            "duration_s": round(self.duration_s, 3),
            "client_wedged_errors": self.client_wedged_errors,
        }


# Exception substrings that mean "chromadb client is in a bad in-process state
# despite the on-disk file being fine" — see the ReplayResult comment above.
_CLIENT_WEDGED_SIGNATURES = (
    "file is not a database",
    "code: 26",
    "Failed to get segments",
)


def _is_client_wedged_exc(exc: BaseException) -> bool:
    msg = str(exc)
    return any(sig in msg for sig in _CLIENT_WEDGED_SIGNATURES)


class _LedgerReplaced(RuntimeError):
    """The ledger was compacted while it was being replayed."""


class _ChangesSince:
    """Follows what is added to a ledger from a moment on."""

    def __init__(self, kb_name: str) -> None:
        self._kb_name = kb_name
        self._path = ledger_path(kb_name)
        with _append_lock(kb_name, self._path):
            self._end = self._path.stat().st_size if self._path.exists() else 0
            self._last_row = self._read_last_row() if self._end else b""

    def _read_last_row(self) -> bytes:
        with self._path.open("rb") as f:
            size = 4096
            while True:
                start = max(0, self._end - size)
                f.seek(start)
                chunk = f.read(self._end - start)
                cut = chunk.rstrip(b"\n").rfind(b"\n") + 1
                if cut or not start:
                    return chunk[cut:]
                size *= 4

    def apply_to(self, state: dict) -> None:
        """Bring a folded state up to date.

        Raises ``_LedgerReplaced`` if the ledger was compacted, by this process
        or another one. The hash of a row covers all rows before it, so while
        the last row is still in its place, nothing before it has changed.
        """
        with _append_lock(self._kb_name, self._path):
            try:
                with self._path.open("rb") as f:
                    f.seek(self._end - len(self._last_row))
                    same = f.read(len(self._last_row)) == self._last_row
                    new = f.read()
            except FileNotFoundError:
                same, new = not self._end, b""
        if not same:
            raise _LedgerReplaced("ledger compacted during the replay")
        rows = new.splitlines(keepends=True)
        if rows:
            self._end += len(new)
            self._last_row = rows[-1]
        for line in rows:
            try:
                row = LedgerRow.from_json(line.decode("utf-8", errors="replace"))
            except Exception:
                continue
            _apply_row_to_state(state, row)


def replay_kb(kb_name: str, since_ts: Optional[float] = None,
              target_path: Optional[Path] = None,
              max_rows: Optional[int] = None) -> ReplayResult:
    """Reconstruct a KB from its ledger.

    Args:
        kb_name:   The KB whose ledger we read (e.g. "memory").
        since_ts:  If given, only re-embed rows newer than this — for
                   incremental drift recovery. None = full rebuild.
        target_path: If given, write to that chromadb path instead of
                   the live KB. Used by the quarterly drill which
                   rebuilds to a scratch dir for verification. None =
                   live KB at workspace/<kb_name>/.
        max_rows:  Safety cap; None = unbounded.

    Re-embedding uses the *current* embed model (via
    chromadb_manager.embed). This is intentional: if the embedding
    model has rotated since the rows were written, the replay updates
    the index to use the new model. Embedding-rotation-tolerant.

    Idempotent: doc_id-keyed via chromadb's upsert. Re-running on a
    full KB is a no-op (or near-no-op if some metadata was updated).

    The live KB stays in use: a document that is changed or deleted while the
    replay runs is left as that change made it.

    With ``since_ts``, documents that the ledger has marked deleted since then
    are deleted: a worker process only notes a deletion. A full replay fills
    gaps and deletes nothing.
    """
    started = time.monotonic()
    result = ReplayResult(ok=False, kb_name=kb_name)

    if not _gate("chromadb_source_ledger_enabled"):
        result.error = "source_ledger_disabled"
        return result

    try:
        from app.memory import chromadb_manager  # late import
        from app.memory.library_store import COSINE, replay_lock
    except Exception as exc:
        result.error = f"chromadb_manager_import: {exc}"
        return result

    # Either use the live client (target_path None) or open a fresh
    # client at the requested path. Drill uses the second path so the
    # rebuild is purely additive — live KB never touched.
    try:
        if target_path is None:
            client = chromadb_manager.get_kb_client(kb_name)
        else:
            import chromadb  # type: ignore
            target_path = Path(target_path)
            target_path.mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(target_path))
    except Exception as exc:
        result.error = f"client_open: {exc}"
        return result

    # Fold add → update → delete chains per (collection, doc_id) so we
    # end up with one "final state" per surviving doc. Deleted docs
    # are skipped entirely. Updates merge text/metadata on top of the
    # latest add for that doc.
    #
    # State shape: state[(collection, doc_id)] = (text, metadata, ts), the
    # doc's final state after all observed ops. None means "deleted — skip
    # this doc in the replay output."
    state: dict[tuple[str, str], Optional[tuple]] = {}
    live = target_path is None
    changes = _ChangesSince(kb_name) if live else None  # before reading
    rows_iter = read_all(kb_name)
    if since_ts is not None:
        # Their older rows too: an update tells only what is new.
        recent = {(row.collection, row.doc_id) for row in read_since(kb_name, since_ts)}
        rows_iter = (row for row in rows_iter if (row.collection, row.doc_id) in recent)

    incomplete: set[tuple[str, str]] = set()
    for row in rows_iter:
        result.rows_seen += 1
        if max_rows is not None and result.rows_seen > max_rows:
            break
        if row.op == OP_UPDATE and state.get((row.collection, row.doc_id)) is None:
            # Update with no prior add — the add row was deleted from the
            # ledger or never captured (rare). Counted as skipped, unless the
            # live KB still has the document: see below.
            result.rows_skipped += 1
            incomplete.add((row.collection, row.doc_id))
        _apply_row_to_state(state, row)
    incomplete -= state.keys()
    if live and incomplete:
        try:
            if _note_updated_in_full(kb_name, client):
                return replay_kb(kb_name, since_ts, max_rows=max_rows)
        except Exception as exc:
            logger.warning("source_ledger.replay_kb: updates in %s wait, their "
                           "documents could not be noted: %s", kb_name, exc)
            result.rows_failed += len(incomplete)
            if _is_client_wedged_exc(exc):
                result.client_wedged_errors += 1
    current = dict(state)  # kept up to date with later changes

    def as_read(key: tuple[str, str]) -> bool:
        """Whether a document is still what the ledger said when it was read.

        Noting the same text again is no change: a worker does it.
        """
        read, now = state[key], current[key]
        return read == now or bool(read and now and read[:2] == now[:2])

    def start_again() -> ReplayResult:
        logger.info("source_ledger.replay_kb: %s compacted meanwhile, "
                    "starting again", kb_name)
        return replay_kb(kb_name, since_ts, max_rows=max_rows)

    # Build per-collection batches from the folded state.
    by_col: dict[str, list[tuple[str, str, dict]]] = {}
    deleted: dict[str, list[str]] = {}
    for (col_name, doc_id), doc in state.items():
        if doc is None:
            deleted.setdefault(col_name, []).append(doc_id)
            continue
        text, metadata, _ts = doc
        if not text or not text.strip():
            result.rows_skipped += 1
            continue
        by_col.setdefault(col_name, []).append((doc_id, text, metadata))

    # Now flush each collection in batches.
    for col_name, rows in by_col.items():
        if col_name not in result.collections_seen:
            result.collections_seen.append(col_name)
        try:
            col = client.get_or_create_collection(
                col_name, **collection_options(kb_name, col_name, rows[0][2]))
        except Exception as exc:
            logger.warning(
                "source_ledger.replay_kb: collection %s open failed: %s",
                col_name, exc,
            )
            result.rows_skipped += len(rows)
            result.rows_failed += len(rows)
            if _is_client_wedged_exc(exc):
                result.client_wedged_errors += 1
            continue

        from app.memory.library_store import only_these_labels

        for batch_start in range(0, len(rows), _REPLAY_BATCH):
            batch = rows[batch_start : batch_start + _REPLAY_BATCH]
            try:
                ids = [doc_id for doc_id, _, _ in batch]
                docs = [text for _, text, _ in batch]
                # None, not {}: ChromaDB refuses an empty set of labels, and
                # with it the whole batch.
                metas = [metadata or None for _, _, metadata in batch]
                # Compute embeddings in a single pass using the live
                # backend. We could let chromadb auto-embed but the
                # gateway has a curated embed function with metal
                # acceleration + caching — use it.
                embeddings = []
                for doc_id, text, _ in batch:
                    try:
                        embeddings.append(chromadb_manager.embed(text))
                    except Exception as exc:
                        # Drop this row from the batch; embed errors
                        # should not nuke the whole replay.
                        logger.debug(
                            "source_ledger.replay_kb: embed failed for doc_id=%s: %s",
                            doc_id, exc,
                        )
                        embeddings.append(None)
                # Filter rows where embed failed.
                keep = [(i, e) for i, e in enumerate(embeddings) if e is not None]
                result.rows_failed += len(batch) - len(keep)
                if not keep:
                    result.rows_skipped += len(batch)
                    continue
                # Changes hold the same lock until they are in the ledger, so
                # none can come between looking them up and storing.
                with replay_lock(kb_name) if live else contextlib.nullcontext():
                    if changes is not None:
                        changes.apply_to(current)
                        keep = [(i, e) for i, e in keep if as_read((col_name, ids[i]))]
                    kept_ids = [ids[i] for i, _ in keep]
                    if kept_ids:
                        # upsert is idempotent on id — exactly what we want.
                        col.upsert(
                            ids=kept_ids,
                            documents=[docs[i] for i, _ in keep],
                            metadatas=only_these_labels(
                                col, kept_ids, [metas[i] for i, _ in keep]),
                            embeddings=[e for _, e in keep],
                        )
                result.rows_upserted += len(kept_ids)
                result.rows_skipped += len(batch) - len(kept_ids)
            except _LedgerReplaced:
                return start_again()
            except Exception as exc:
                logger.warning(
                    "source_ledger.replay_kb: batch upsert failed kb=%s col=%s: %s",
                    kb_name, col_name, exc,
                )
                result.rows_skipped += len(batch)
                result.rows_failed += len(batch)
                if _is_client_wedged_exc(exc):
                    result.client_wedged_errors += 1
                continue

    for col_name, gone in deleted.items() if live and since_ts is not None else ():
        try:
            col = client.get_or_create_collection(col_name, **collection_options(kb_name, col_name))
            with replay_lock(kb_name):
                changes.apply_to(current)
                gone = [doc_id for doc_id in gone if as_read((col_name, doc_id))]
                stored = list(col.get(ids=gone, include=[]).get("ids") or []) if gone else []
                if stored:
                    col.delete(ids=stored)
            result.rows_deleted += len(stored)
        except _LedgerReplaced:
            return start_again()
        except Exception as exc:
            logger.warning(
                "source_ledger.replay_kb: deletion failed kb=%s col=%s: %s",
                kb_name, col_name, exc,
            )
            result.rows_failed += len(gone)
            if _is_client_wedged_exc(exc):
                result.client_wedged_errors += 1

    result.duration_s = time.monotonic() - started
    result.ok = True
    return result


# ── Bootstrap (back-fill ledger from existing chromadb contents) ─────────


def _note_updated_in_full(kb_name: str, client: Any) -> int:
    """Note the documents of a live KB of which the ledger has updates only.

    An update tells what is new. Without the rest, a rebuild leaves the
    document out, and what a worker process has changed never reaches the KB.
    Returns how many documents were noted; raises if that is not possible.
    """
    from app.memory.library_store import replay_lock

    noted = 0
    # Nobody may delete such a document before it is noted.
    with replay_lock(kb_name), _append_lock(kb_name, ledger_path(kb_name)):
        known: set[tuple[str, str]] = set()
        updates: dict[str, dict[str, list[LedgerRow]]] = {}
        for row in read_all(kb_name):
            if (row.collection, row.doc_id) in known:
                continue
            if row.op == OP_UPDATE:
                updates.setdefault(row.collection, {}).setdefault(
                    row.doc_id, []).append(row)
            else:
                known.add((row.collection, row.doc_id))
                updates.get(row.collection, {}).pop(row.doc_id, None)
        for col in client.list_collections() if any(updates.values()) else ():
            rows = updates.get(col.name)
            if not rows:
                continue
            found = col.get(ids=list(rows), include=["documents", "metadatas"])
            documents = []
            for doc_id, text, labels in zip(
                    found["ids"], found["documents"], found["metadatas"]):
                state = {(col.name, doc_id): (text or "", labels or {}, 0.0)}
                for row in rows[doc_id]:
                    _apply_row_to_state(state, row)
                text, labels, _ts = state[(col.name, doc_id)]
                if text:    # else there is nothing to embed
                    documents.append((doc_id, text, labels))
            if len(_append_rows(kb_name, OP_ADD, col.name, documents)) < len(documents):
                raise OSError(f"the ledger of {kb_name} could not be written")
            noted += len(documents)
    return noted


def bootstrap_kb(kb_name: str, max_rows: Optional[int] = None) -> dict:
    """One-time back-fill: walks every collection in the KB, dumps all
    rows to the ledger if not already present.

    This is for migrating existing data into the new ledger primitive.
    After running once per KB, normal dual-writes keep the ledger
    current — bootstrap is then a no-op.

    Idempotent on doc_id. Safe to interrupt and re-run.

    Failure-isolated; returns a dict with stats + any per-collection
    errors.
    """
    info: dict[str, Any] = {
        "kb_name": kb_name,
        "ok": False,
        "rows_added": 0,
        "rows_already_present": 0,
        "collections": {},
        "error": None,
    }

    if not _gate("chromadb_source_ledger_enabled"):
        info["error"] = "source_ledger_disabled"
        return info
    if not _gate("chromadb_ledger_bootstrap_enabled"):
        info["error"] = "bootstrap_disabled"
        return info

    from app.memory.library_store import library_lock

    try:
        # A passage deleted after it is read here would be noted as a new one.
        with library_lock(kb_name):
            return _fill_ledger(kb_name, max_rows, info)
    except OSError as exc:
        info["error"] = f"bootstrap: {exc}"
        return info


def _fill_ledger(kb_name: str, max_rows: Optional[int], info: dict) -> dict:
    """Note every passage of a KB that the ledger has no row for."""
    # Build a set of (collection, doc_id) we already have in the
    # ledger so we can skip duplicates fast.
    seen: set[tuple[str, str]] = set()
    for row in read_all(kb_name):
        seen.add((row.collection, row.doc_id))

    try:
        from app.memory import chromadb_manager  # type: ignore
    except Exception as exc:
        info["error"] = f"chromadb_manager_import: {exc}"
        return info

    try:
        client = chromadb_manager.get_kb_client(kb_name)
        info["rows_added"] = _note_updated_in_full(kb_name, client)
        collections = client.list_collections()
    except Exception as exc:
        info["error"] = f"list_collections: {exc}"
        return info

    for col_obj in collections:
        col_name = getattr(col_obj, "name", None) or str(col_obj)
        col_info = {"added": 0, "skipped": 0, "error": None}
        info["collections"][col_name] = col_info
        try:
            # Use get() with no filter to fetch all rows. For very
            # large collections this can be memory-heavy; cap at a
            # reasonable maximum per pass (the daemon re-runs daily).
            data = col_obj.get(include=["documents", "metadatas"])
        except Exception as exc:
            col_info["error"] = f"get_failed: {exc}"
            continue
        ids = data.get("ids") or []
        docs = data.get("documents") or []
        metas = data.get("metadatas") or [{}] * len(ids)
        for i, doc_id in enumerate(ids):
            if (col_name, doc_id) in seen:
                col_info["skipped"] += 1
                info["rows_already_present"] += 1
                continue
            text = docs[i] if i < len(docs) else ""
            metadata = metas[i] if i < len(metas) else {}
            if not text:
                # No text to re-embed from — skip; the row is
                # unrecoverable anyway.
                col_info["skipped"] += 1
                continue
            row = append_row(
                kb_name, col_name, doc_id, text, metadata or {},
            )
            if row is not None:
                col_info["added"] += 1
                info["rows_added"] += 1
                seen.add((col_name, doc_id))
            if max_rows is not None and info["rows_added"] >= max_rows:
                break
        if max_rows is not None and info["rows_added"] >= max_rows:
            break

    info["ok"] = True
    return info


# ── Drift detection ──────────────────────────────────────────────────────


@dataclass
class DriftResult:
    kb_name: str
    ledger_rows: int = 0
    kb_rows_by_collection: dict[str, int] = field(default_factory=dict)
    kb_rows_total: int = 0
    ledger_rows_by_collection: dict[str, int] = field(default_factory=dict)
    drift_pct: float = 0.0
    needs_replay: bool = False
    direction: str = ""  # "kb_short" (KB missing rows) | "ledger_short" | "in_sync"

    def to_dict(self) -> dict:
        return {
            "kb_name": self.kb_name,
            "ledger_rows": self.ledger_rows,
            "kb_rows_by_collection": self.kb_rows_by_collection,
            "kb_rows_total": self.kb_rows_total,
            "ledger_rows_by_collection": self.ledger_rows_by_collection,
            "drift_pct": round(self.drift_pct, 4),
            "needs_replay": self.needs_replay,
            "direction": self.direction,
        }


# 5% drift threshold — below this we don't take corrective action. Drift
# is normal during a high-write window (writes go to chromadb first,
# ledger slightly after on a slow disk). 5% is also above the noise
# from in-flight transactions.
DRIFT_REPLAY_THRESHOLD = 0.05


def check_drift(kb_name: str) -> DriftResult:
    """Compare KB row count vs ledger row count.

    KB short = chromadb has fewer rows than the ledger does → the
    chromadb file was rebuilt, lost rows; replay to reconstruct.
    Ledger short = chromadb has more rows than the ledger → the
    ledger is missing rows; bootstrap will catch it.

    The drill triggers replay only when KB is short (i.e. data was
    lost). Ledger-short is repaired by bootstrap, not replay.
    """
    result = DriftResult(kb_name=kb_name)

    # Count the documents the ledger says should exist, not its rows: updates
    # and deletions are rows too, and would look like lost data.
    state, _ = _fold_ledger_from(ledger_path(kb_name), 0)
    for (collection, _doc_id), row in state.items():
        if row is None:
            continue
        result.ledger_rows += 1
        result.ledger_rows_by_collection[collection] = (
            result.ledger_rows_by_collection.get(collection, 0) + 1
        )

    try:
        from app.memory import chromadb_manager  # type: ignore
        client = chromadb_manager.get_kb_client(kb_name)
        for col_obj in client.list_collections():
            try:
                cnt = col_obj.count()
            except Exception:
                cnt = 0
            name = getattr(col_obj, "name", None) or str(col_obj)
            result.kb_rows_by_collection[name] = int(cnt)
            result.kb_rows_total += int(cnt)
    except Exception:
        logger.debug("source_ledger.check_drift: kb introspect failed", exc_info=True)

    if result.ledger_rows == 0 and result.kb_rows_total == 0:
        result.direction = "in_sync"
        return result
    # Compute drift in the direction "ledger has more than KB" — the
    # case where replay would help. Negative drift = KB has more rows
    # than ledger, which means bootstrap (not replay) is the fix.
    if result.ledger_rows == 0:
        result.drift_pct = 0.0
        result.direction = "ledger_short"
        return result
    if result.kb_rows_total > result.ledger_rows:
        result.direction = "ledger_short"
        result.drift_pct = (result.kb_rows_total - result.ledger_rows) / max(1, result.ledger_rows)
        return result
    if result.kb_rows_total < result.ledger_rows:
        result.direction = "kb_short"
        result.drift_pct = (result.ledger_rows - result.kb_rows_total) / max(1, result.ledger_rows)
        if result.drift_pct >= DRIFT_REPLAY_THRESHOLD:
            result.needs_replay = True
        return result
    result.direction = "in_sync"
    return result


# ── KB discovery ─────────────────────────────────────────────────────────


def list_kbs() -> list[str]:
    """All KBs that have a ChromaDB database or a ledger.

    Either can be there without the other: the database is in another folder
    if ``CHROMA_DATA_ROOT`` is set, and gone if the KB is to be rebuilt.
    Skips quarantined snapshots, derived backup dirs, etc.
    """
    from app.memory.chromadb_integrity import chromadb_kbs, is_set_aside

    folders = [path.parent for path in chromadb_kbs()]
    folders += [path.parent for path in _workspace_root().glob(f"*/{LEDGER_FILENAME}")]
    return sorted({folder.name for folder in folders if not is_set_aside(folder)})


# ── Compaction ───────────────────────────────────────────────────────────


_HISTORY_DIRNAME = ".source_ledger_history"
_COMPACTION_MIN_ROWS = 100
_COMPACTION_MIN_REDUCTION_PCT = 0.20
_COMPACTION_MAX_TAIL_PASSES = 3  # iter-3: race-window tail-stabilization

# B5 (2026-05-18) — tiered history retention. Keep the N most-recent
# compaction snapshots uncompressed for quick walking; gzip everything
# older. ~80% disk reduction on JSONL with no audit-trail loss. 52 ≈
# one year of weekly compactions at default cadence.
_HISTORY_KEEP_UNCOMPRESSED = 52


@dataclass
class CompactionResult:
    ok: bool
    kb_name: str
    rows_before: int = 0
    rows_after: int = 0
    rows_dropped: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    history_path: str = ""
    skipped_reason: str = ""
    error: str = ""
    duration_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "kb_name": self.kb_name,
            "rows_before": self.rows_before,
            "rows_after": self.rows_after,
            "rows_dropped": self.rows_dropped,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "history_path": self.history_path,
            "skipped_reason": self.skipped_reason,
            "error": self.error,
            "duration_s": round(self.duration_s, 3),
        }


def _apply_row_to_state(state: dict, row: LedgerRow) -> None:
    """Apply one ledger row to a per-doc folded state in place.

    Same semantics as the inline fold inside ``compact_ledger`` — kept
    as a helper so the tail-stabilization loop can apply tail rows
    DIRECTLY onto the base state (orphan updates can find their prior
    add in the base; deletes propagate correctly).

    Update metadata handling (iter-3): the no-change sentinel preserves
    prior metadata; an explicit ``{}`` clears; anything else overwrites.
    """
    key = (row.collection, row.doc_id)
    if row.op == OP_ADD:
        state[key] = (row.text, dict(row.metadata or {}), row.ts)
    elif row.op == OP_UPDATE:
        prior = state.get(key)
        if prior is None:
            return  # orphan update — no prior add (within full ledger)
        merged_text = row.text or prior[0]
        if _is_no_change_sentinel(row.metadata):
            merged_meta = prior[1]
        else:
            merged_meta = dict(row.metadata or {})
        state[key] = (merged_text, merged_meta, row.ts)
    elif row.op == OP_DELETE:
        state[key] = None


def _fold_ledger_from(ledger: Path, start_offset: int,
                     base_state: Optional[dict] = None) -> tuple[dict, int]:
    """Fold ledger rows starting at byte offset ``start_offset``.

    Returns ``(state, rows_seen)``. When ``base_state`` is supplied
    the rows are applied onto it directly (so a tail update can find
    its prior add in the head); otherwise a fresh state dict is
    built. The base_state path is what the tail-stabilization loop
    in ``compact_ledger`` uses.

    Failure-isolated: malformed lines are skipped.
    """
    state = base_state if base_state is not None else {}
    rows = 0
    if not ledger.exists():
        return state, 0
    try:
        with ledger.open("rb") as f:
            f.seek(start_offset)
            for raw in f:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    row = LedgerRow.from_json(line)
                except Exception:
                    continue
                rows += 1
                _apply_row_to_state(state, row)
    except OSError:
        pass
    return state, rows


def count_surviving(kb_name: str, max_rows: Optional[int] = None) -> int:
    """How many documents a replay of (the first ``max_rows`` rows of) the
    ledger brings back. Updates and deletions are rows, but not documents."""
    state: dict = {}
    for seen, row in enumerate(read_all(kb_name)):
        if max_rows is not None and seen >= max_rows:
            break
        _apply_row_to_state(state, row)
    return sum(1 for row in state.values() if row is not None)


def noted_rows(
    kb_name: str, collection: str, stored: Optional[dict[str, tuple[str, dict]]] = None,
) -> dict[str, Optional[tuple[str, dict]]]:
    """The text and labels each document of ``collection`` has after a full
    replay, by doc id. None for one that the replay would delete.

    Some documents the ledger has updates of, but not the rest. ``stored`` is
    what the library has: they are left out if it is not given.
    """
    known = {(collection, doc_id): (text or "", labels or {}, 0.0)
             for doc_id, (text, labels) in (stored or {}).items()}
    state, _ = _fold_ledger_from(ledger_path(kb_name), 0, base_state=known)
    return {doc_id: row and row[:2]
            for (name, doc_id), row in state.items() if name == collection}


def waiting_ids(kb_name: str, collection: str) -> list[str]:
    """The documents noted since the oldest write of a worker process that still
    waits. For all others the library is right: not every change to it is noted."""
    waiting = waiting_writes(kb_name)
    if not waiting:
        return []
    return list(dict.fromkeys(row.doc_id for row in read_since(kb_name, min(waiting))
                              if row.collection == collection))


def surviving_ids(kb_name: str, collection: str, where: Optional[dict] = None) -> list[str]:
    """Doc ids a full replay would bring back into ``collection``, or those of
    them that have the labels ``where``."""
    return [
        doc_id for doc_id, row in noted_rows(kb_name, collection).items()
        if row is not None and matches(row[1], where)
    ]


def matches(labels: dict, where: Optional[dict]) -> bool:
    """Whether labels match a ChromaDB filter, judged as ChromaDB does it.

    For rows that the library does not have yet. A filter that is not known
    here raises: a deletion must not pass over rows in silence.
    """
    def meets(key: str, wanted: Any) -> bool:
        if key == "$and":
            return all(matches(labels, part) for part in wanted)
        if key == "$or":
            return any(matches(labels, part) for part in wanted)
        conditions = wanted if isinstance(wanted, dict) else {"$eq": wanted}
        return all(_compare(labels.get(key), operator, operand)
                   for operator, operand in conditions.items())

    return all(meets(key, wanted) for key, wanted in (where or {}).items())


_IN_ORDER = {"$gt": gt, "$gte": ge, "$lt": lt, "$lte": le}


def _compare(value: Any, operator: str, operand: Any) -> bool:
    if operator == "$ne":       # also true without the label, as in ChromaDB
        return not _compare(value, "$eq", operand)
    if operator == "$nin":
        return not _compare(value, "$in", operand)
    if operator == "$in":
        return any(_compare(value, "$eq", one) for one in operand)
    if operator == "$eq":       # True is not 1 there
        return value == operand and isinstance(value, bool) == isinstance(operand, bool)
    if operator in _IN_ORDER:
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and _IN_ORDER[operator](value, operand))
    raise ValueError(f"a filter with {operator} cannot be applied to the ledger")


def compact_ledger(kb_name: str, force: bool = False) -> CompactionResult:
    """Fold ``.source_ledger.jsonl`` into its minimum-equivalent form.

    Algorithm (race-safe via tail-stabilization loop):

      1. Record live ledger byte size at entry (``start_size``).
      2. Walk the current ledger in order. Maintain a per-doc_id folded
         state: latest add/update wins; delete removes the entry.
      3. Write the surviving state to a temporary
         ``.source_ledger.jsonl.compacted`` file with a fresh hash
         chain (genesis link, new prev_hash linkage).
      4. **Tail-stabilization** — re-stat the live ledger. If it has
         grown since ``start_size`` (a concurrent writer appended
         rows while we were folding), read the new tail rows, apply
         their ops onto the in-memory state, and rewrite the
         compacted file. Loop up to ``_COMPACTION_MAX_TAIL_PASSES``.
         Each pass shrinks the race window; in practice 1-2 passes
         suffice for any realistic write rate.
      5. Snapshot the live ledger into
         ``.source_ledger_history/<UTC-ts>.jsonl`` so the full
         pre-compaction history is recoverable on demand.
      6. Atomic-rename ``.compacted`` over the live ledger.

    Without the tail-stabilization loop, writes appended between
    steps 1 and 6 would be present in the history snapshot but
    missing from the new live ledger — replay would silently lose
    them until the next backfill from history. The loop closes the
    race without needing cross-process write locks.

    Gates:
      * ``force=False`` (default) skips when the ledger has fewer than
        ``_COMPACTION_MIN_ROWS`` rows OR folding would reduce row count
        by less than ``_COMPACTION_MIN_REDUCTION_PCT``.
      * Disabled entirely when the source-ledger master switch is OFF.

    Hash chain semantics: compacted ledger uses a NEW genesis link.
    External verifiers should treat the history file as the authority
    for the pre-compaction chain.

    Returns a ``CompactionResult``. Failure-isolated end-to-end.
    """
    started = time.monotonic()
    result = CompactionResult(ok=False, kb_name=kb_name)

    if not _gate("chromadb_source_ledger_enabled"):
        result.skipped_reason = "source_ledger_disabled"
        return result

    ledger = ledger_path(kb_name)
    if not ledger.exists():
        result.skipped_reason = "ledger_missing"
        return result

    try:
        result.bytes_before = ledger.stat().st_size
        result.rows_before = count_rows(kb_name)
        if not force and result.rows_before < _COMPACTION_MIN_ROWS:
            result.skipped_reason = "below_min_rows"
            result.ok = True
            return result

        # ── Fold pass (initial) ─────────────────────────────────
        # Record the byte offset we read up to so the tail-
        # stabilization loop knows where to pick up if writers
        # appended rows during the fold.
        snapshot_size = ledger.stat().st_size
        state, rows_consumed = _fold_ledger_from(ledger, start_offset=0)

        # ── Tail-stabilization loop ─────────────────────────────
        # If the live ledger grew while we were folding, apply the
        # new tail rows DIRECTLY onto the base state (so tail updates
        # can find their prior adds from the head). Loop until the
        # ledger size stops changing between reads, bounded by
        # ``_COMPACTION_MAX_TAIL_PASSES`` to avoid livelock under a
        # sustained write storm.
        tail_passes = 0
        for _ in range(_COMPACTION_MAX_TAIL_PASSES):
            current_size = ledger.stat().st_size
            if current_size == snapshot_size:
                break  # ledger is stable
            _, tail_consumed = _fold_ledger_from(
                ledger, start_offset=snapshot_size, base_state=state,
            )
            rows_consumed += tail_consumed
            snapshot_size = current_size
            tail_passes += 1

        result.rows_before = rows_consumed  # actual rows folded

        surviving = [
            (col, doc_id, val)
            for (col, doc_id), val in state.items()
            if val is not None and val[0] and val[0].strip()
        ]
        result.rows_after = len(surviving)
        result.rows_dropped = result.rows_before - result.rows_after

        if not force and result.rows_before > 0:
            reduction = result.rows_dropped / result.rows_before
            if reduction < _COMPACTION_MIN_REDUCTION_PCT:
                result.skipped_reason = (
                    f"below_min_reduction ({reduction:.2%} < "
                    f"{_COMPACTION_MIN_REDUCTION_PCT:.2%})"
                )
                result.ok = True
                return result

        # Stable order so re-compacting an already-compacted ledger
        # produces a byte-identical file.
        surviving.sort(key=lambda x: (x[0], x[1]))

        compacted = ledger.with_suffix(ledger.suffix + ".compacted")
        prev = GENESIS_HASH
        with compacted.open("w", encoding="utf-8") as f:
            for col, doc_id, val in surviving:
                text, meta, ts_v = val
                payload = {
                    "ts": ts_v,
                    "collection": col,
                    "doc_id": doc_id,
                    "text": text,
                    "metadata": meta,
                    "prev_hash": prev,
                }
                h = _compute_hash(prev, payload)
                row_dict = {
                    "ts": ts_v,
                    "op": OP_ADD,
                    "collection": col,
                    "doc_id": doc_id,
                    "text": text,
                    "metadata": meta,
                    "prev_hash": prev,
                    "hash": h,
                }
                f.write(_canonical_json(row_dict) + "\n")
                prev = h

        # ── Final tail-stabilization + history snapshot + swap ──
        # Take the append lock for the entire critical section so a
        # writer cannot append a row between the final fold and the
        # atomic rename. Without this lock the late row would land in
        # the history hard-link (which captures the OLD inode) but
        # NOT in the new live ledger — replay would silently lose it
        # until the next history backfill.
        #
        # The expensive part of compaction (full fold + compacted-
        # file write above) is OUTSIDE the lock; only the final
        # fold-pass + history snapshot + rename are serialized
        # against writers. Lock hold is bounded by tail size, not
        # ledger size.
        with _append_lock(kb_name, ledger):
            if waiting_writes(kb_name):
                # Deletions are left out of the compacted ledger. The library
                # would never hear of those it does not have yet.
                compacted.unlink(missing_ok=True)
                result.skipped_reason = "worker_writes_waiting"
                result.ok = True
                return result
            final_size = ledger.stat().st_size
            if final_size > snapshot_size:
                _, tail_consumed = _fold_ledger_from(
                    ledger, start_offset=snapshot_size, base_state=state,
                )
                rows_consumed += tail_consumed
                snapshot_size = final_size
                # Rewrite compacted with the final state.
                surviving = [
                    (col, doc_id, val)
                    for (col, doc_id), val in state.items()
                    if val is not None and val[0] and val[0].strip()
                ]
                surviving.sort(key=lambda x: (x[0], x[1]))
                prev = GENESIS_HASH
                with compacted.open("w", encoding="utf-8") as f:
                    for col, doc_id, val in surviving:
                        text, meta, ts_v = val
                        payload = {
                            "ts": ts_v, "collection": col, "doc_id": doc_id,
                            "text": text, "metadata": meta, "prev_hash": prev,
                        }
                        h = _compute_hash(prev, payload)
                        row_dict = {
                            "ts": ts_v, "op": OP_ADD, "collection": col,
                            "doc_id": doc_id, "text": text, "metadata": meta,
                            "prev_hash": prev, "hash": h,
                        }
                        f.write(_canonical_json(row_dict) + "\n")
                        prev = h
                result.rows_before = rows_consumed
                result.rows_after = len(surviving)
                result.rows_dropped = result.rows_before - result.rows_after

            # Snapshot pre-compaction history BEFORE the atomic swap.
            # Hard-link if possible (no extra disk); fall back to copy.
            history_dir = ledger.parent / _HISTORY_DIRNAME
            history_dir.mkdir(parents=True, exist_ok=True)
            history_name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ.jsonl")
            history_file = history_dir / history_name
            try:
                os.link(ledger, history_file)
            except (OSError, AttributeError):
                try:
                    import shutil
                    shutil.copy2(ledger, history_file)
                except Exception as exc:
                    compacted.unlink(missing_ok=True)
                    result.error = f"history_archive_failed: {exc}"
                    return result
            result.history_path = str(history_file)

            # Atomic swap.
            os.replace(compacted, ledger)
            result.bytes_after = ledger.stat().st_size
            result.ok = True

        # B5 (2026-05-18) — tiered retention on the history dir. Gzip
        # snapshots older than the keep-window (default 52 ≈ one year
        # of weekly compactions). Audit-trail preserved; ~80% disk
        # reduction on JSONL. Failure-isolated — a rotation problem
        # never invalidates the just-completed compaction.
        try:
            _rotate_history(kb_name)
        except Exception:
            logger.debug(
                "source_ledger.compact_ledger: _rotate_history raised",
                exc_info=True,
            )
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    result.duration_s = time.monotonic() - started
    return result


def list_history(kb_name: str) -> list[Path]:
    """Return historical (pre-compaction) ledger snapshots, newest
    first. Concatenating these in reverse-chronological order with the
    current ledger reconstructs the full pre-compaction chain.

    Includes both uncompressed ``*.jsonl`` and tiered-compressed
    ``*.jsonl.gz`` files (B5, 2026-05-18). Callers that need to read
    a snapshot should use :func:`open_history` which handles both.
    """
    base = ledger_path(kb_name).parent / _HISTORY_DIRNAME
    if not base.exists():
        return []
    candidates: list[Path] = []
    candidates.extend(base.glob("*.jsonl"))
    candidates.extend(base.glob("*.jsonl.gz"))
    return sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)


def open_history(path: Path):
    """Open a history snapshot for line-by-line reading regardless of
    whether it's been gzipped by ``_rotate_history``. Returns a
    context-manager file-like in text mode.

    Use this in any future tool that needs to walk archived
    pre-compaction event traces; never assume the extension.
    """
    if str(path).endswith(".jsonl.gz"):
        import gzip
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, "r", encoding="utf-8")


def _rotate_history(
    kb_name: str, *, keep_uncompressed: int = _HISTORY_KEEP_UNCOMPRESSED,
) -> dict:
    """Tiered retention for ``.source_ledger_history/``: keep the
    ``keep_uncompressed`` newest snapshots as plain ``.jsonl``, gzip
    everything older. ~80% disk reduction on JSONL — fully reversible,
    audit-trail preserved.

    Idempotent. Failure-isolated per file: a gzip error on one snapshot
    never blocks the rest. Returns a small dict for logging.

    Called from :func:`compact_ledger` after the new snapshot is in
    place. The compaction caller swallows any exception we raise.
    """
    summary = {
        "kept_uncompressed": 0,
        "newly_compressed": 0,
        "already_compressed": 0,
        "errors": 0,
    }
    base = ledger_path(kb_name).parent / _HISTORY_DIRNAME
    if not base.exists():
        return summary

    snapshots = sorted(
        list(base.glob("*.jsonl")) + list(base.glob("*.jsonl.gz")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,  # newest first
    )

    head, tail = snapshots[:keep_uncompressed], snapshots[keep_uncompressed:]
    summary["kept_uncompressed"] = sum(
        1 for p in head if str(p).endswith(".jsonl")
    )

    for p in tail:
        if str(p).endswith(".jsonl.gz"):
            summary["already_compressed"] += 1
            continue
        # Plain .jsonl that's now beyond the keep-window — gzip it.
        gz_path = p.with_suffix(p.suffix + ".gz")
        try:
            import gzip
            import shutil
            tmp = gz_path.with_suffix(".gz.tmp")
            with open(p, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, gz_path)
            # Preserve the original mtime so age-based sort stays stable.
            stat = p.stat()
            try:
                os.utime(gz_path, (stat.st_atime, stat.st_mtime))
            except OSError:
                pass
            p.unlink()
            summary["newly_compressed"] += 1
        except Exception:
            logger.debug(
                "source_ledger._rotate_history: gzip failed for %s",
                p, exc_info=True,
            )
            summary["errors"] += 1
            # Leave the .jsonl in place; next rotation will retry.
            # Remove the half-written .gz / .gz.tmp if it exists.
            for stale in (gz_path, gz_path.with_suffix(".gz.tmp")):
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass

    return summary


# ── Operator-facing state summary ────────────────────────────────────────


def state_summary() -> dict:
    """One-shot health summary for ``/api/cp/source-ledger/state``.

    Per-KB:
      * ``ledger_rows``           — count of rows on disk
      * ``ledger_bytes``          — file size
      * ``ledger_age_s``          — seconds since last write
      * ``chain_ok``              — verify_chain result
      * ``chain_first_bad_row``   — for triage if chain broken
      * ``compaction_history``    — list of historical snapshots (count + bytes)
      * ``last_compaction_at``    — ts from daemon state file
      * ``offhost_state``         — per-destination ``{last_upload_ts, last_object_key}``

    Failure-isolated — any per-KB exception is captured in the row's
    ``error`` field, not propagated. Read-only; never mutates anything.
    """
    out: dict[str, Any] = {"kbs": []}
    now = time.time()

    # Daemon-tracked compaction state (best-effort).
    last_compactions: dict[str, float] = {}
    try:
        ws_root = _workspace_root()
        comp_state = ws_root / "healing" / "source_ledger_compaction_state.json"
        if comp_state.exists():
            last_compactions = json.loads(comp_state.read_text()) or {}
    except Exception:
        last_compactions = {}

    for kb_name in list_kbs():
        row: dict[str, Any] = {"name": kb_name}
        try:
            ledger = ledger_path(kb_name)
            if ledger.exists():
                stat = ledger.stat()
                row["ledger_rows"] = count_rows(kb_name)
                row["ledger_bytes"] = stat.st_size
                row["ledger_age_s"] = int(now - stat.st_mtime)
            else:
                row["ledger_rows"] = 0
                row["ledger_bytes"] = 0
                row["ledger_age_s"] = None

            # Chain verify is the slowest piece — cap by KB row count
            # so a giant ledger doesn't make this endpoint stall.
            if row["ledger_rows"] < 50000:
                verify = verify_chain(kb_name)
                row["chain_ok"] = verify.ok
                row["chain_first_bad_row"] = verify.first_bad_row
                row["chain_first_bad_reason"] = verify.first_bad_reason
            else:
                # Skip verify on huge ledgers — operators can run the
                # quarterly drill if they want the full check.
                row["chain_ok"] = None
                row["chain_first_bad_row"] = -1
                row["chain_first_bad_reason"] = "skipped_large_ledger"

            history = list_history(kb_name)
            row["history_count"] = len(history)
            row["history_bytes"] = 0
            for h in history:
                try:
                    row["history_bytes"] += h.stat().st_size
                except OSError:
                    pass

            row["last_compaction_at"] = last_compactions.get(kb_name)

            # Off-host state per destination.
            offhost: dict[str, dict] = {}
            for dest in ("s3", "gdrive"):
                state_file = ledger.parent / f".source_ledger_{dest}_state.json"
                if state_file.exists():
                    try:
                        offhost[dest] = json.loads(state_file.read_text())
                    except Exception:
                        offhost[dest] = {"error": "state_parse_failed"}
                else:
                    offhost[dest] = None
            row["offhost"] = offhost
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
        out["kbs"].append(row)
    return out


# ── Runtime-settings gates ───────────────────────────────────────────────


def _gate(name: str, default: bool = True) -> bool:
    """Failure-isolated runtime_settings read. Default True so missing
    settings file means protection stays ON."""
    try:
        from app import runtime_settings  # type: ignore
        getter = getattr(runtime_settings, f"get_{name}", None)
        if getter is not None:
            return bool(getter())
        return bool(runtime_settings._ensure_initialized().get(name, default))
    except Exception:
        return default
