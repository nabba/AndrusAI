"""
library_store.py — loss-safe operations shared by every ChromaDB library.

The per-library stores (knowledge, episteme, philosophy, experiential,
aesthetics, tensions) each had their own copy of "open, add, replace, empty".
The copies shared four faults, all of which lose text without saying so:

  * a collection whose vectors had an unexpected length was deleted on open;
  * new passages were numbered from ``count()``, so after any deletion they
    took numbers still in use, and ChromaDB silently ignores an ``add`` of an
    existing id;
  * replacing a text removed the old copy before the new one was embedded, so
    an embedding outage in between lost the text;
  * emptying a collection left no deletions in the source ledger, so the next
    ledger replay brought everything back.

Rules kept here: opening and searching never delete; a replacement is in place
before the old copy goes; a deletion, or a change of what the ledger knows, is
recorded in the source ledger before it happens; one change at a time per
library.

What the owner deletes goes through ``delete_passages``. Automatic pruning
(cache, retention) may note its deletions afterwards: it prunes again.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import importlib
import logging
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

logger = logging.getLogger(__name__)

_LOCKS: dict[str, threading.RLock] = {}
_CHANGES: dict[str, threading.RLock] = {}
_TURNS: dict[str, _Turn] = {}
_LOCKS_GUARD = threading.Lock()

COSINE: dict[str, str] = {"hnsw:space": "cosine"}
_BATCH = 50

# Libraries that keep their own ChromaDB directory. Everything else is a
# collection in the main memory store.
_LIBRARIES: tuple[str, ...] = (
    "episteme", "experiential", "philosophy", "aesthetics", "tensions",
)


def store_for_collection(name: str) -> Any | None:
    """Return the library store that holds collection ``name``. Its ``query``
    takes the text, the number of results, ``where_filter`` and ``min_score``.
    A library that also holds lessons leaves out those that are not for use:
    its ``search_all`` has them too.

    None means the collection is in the main memory store. Asking the main
    store for a library's collection finds nothing and leaves an empty
    collection behind.
    """
    for library in _LIBRARIES:
        config = importlib.import_module(f"app.{library}.config")
        if config.COLLECTION_NAME == name:
            return importlib.import_module(f"app.{library}.vectorstore").get_store()

    from app.knowledge_base.business_store import BUSINESS_KB_PREFIX
    from app.knowledge_base.config import CHROMA_COLLECTION_NAME
    if name == CHROMA_COLLECTION_NAME or name.startswith(BUSINESS_KB_PREFIX):
        from app.knowledge_base.vectorstore import KnowledgeStore
        return KnowledgeStore(collection_name=name)
    return None


def dimension_mismatch(col: Any) -> tuple[int, int] | None:
    """Return ``(stored, expected)`` vector lengths when they differ."""
    from app.memory.chromadb_manager import get_embed_dim

    try:
        if col.count() == 0:
            return None
        sample = col.peek(1) or {}
        embeddings = sample.get("embeddings")
        if embeddings is None or len(embeddings) == 0 or embeddings[0] is None:
            return None
        stored, expected = len(embeddings[0]), int(get_embed_dim())
    except Exception:
        logger.debug("library_store: vector length check failed", exc_info=True)
        return None
    return (stored, expected) if stored and stored != expected else None


def warn_on_mismatch(col: Any, name: str) -> tuple[int, int] | None:
    """Log and return a vector length mismatch. The collection is left as is."""
    mismatch = dimension_mismatch(col)
    if mismatch is None:
        return None
    logger.error(
        "ChromaDB: dimension mismatch in '%s' (stored=%d, model=%d). The "
        "collection is kept, but cannot be searched or added to. Set the "
        "embedding model back, or rebuild the library from its ledger: "
        "docs/MEMORY_ARCHITECTURE.md 3.6.",
        name, *mismatch,
    )
    return mismatch


def open_collection(client: Any, name: str) -> Any:
    """Open or create a cosine collection. Never deletes existing data."""
    col = client.get_or_create_collection(name=name, metadata=dict(COSINE))
    warn_on_mismatch(col, name)
    return col


def passage_ids(prefix: str, source: str, passages: list[str]) -> list[str]:
    """Ids that stay the same for the same text at the same place."""
    return [
        f"{prefix}_" + hashlib.sha256(
            f"{source}\x1f{index}\x1f{passage}".encode()
        ).hexdigest()[:24]
        for index, passage in enumerate(passages)
    ]


@contextmanager
def library_lock(kb: str) -> Iterator[None]:
    """Let one change at a time into a library, from any process.

    Two uploads of one text at the same time would otherwise keep both
    versions, or delete each other's. Raises OSError if other processes would
    not see the lock.
    """
    from app.memory.source_ledger import ledger_path, one_at_a_time

    with _LOCKS_GUARD:
        change = _CHANGES.setdefault(kb, threading.RLock())
    # In this order: whoever waits for another process must not hold up a replay.
    file = ledger_path(kb).with_name(".library.lock")
    with one_at_a_time(change, file, or_refuse=True), replay_lock(kb):
        yield


def replay_lock(kb: str) -> threading.RLock:
    """The part of ``library_lock`` that a replay takes, and that is only known
    to this process.

    A replay must not wait for a worker process. A worker that writes a long
    text asks for many, and they would take every thread that the gateway
    needs to answer the worker.
    """
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(kb, threading.RLock())


# A file system without locks answers with one of these.
NO_LOCKS = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.ENOLCK}


class _Turn:
    """A lock that other processes see too. It can be asked for without
    waiting, and given back by another thread than the one that took it.

    Taking it raises OSError when other processes would not see it, unless
    that is so on this file system for good."""

    def __init__(self, library: str) -> None:
        self._library = library
        self._lock = threading.Lock()
        self._file: IO[str] | None = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        end = time.monotonic() + timeout if timeout >= 0 else float("inf")
        while not self._take():
            if not blocking or time.monotonic() >= end:
                return False
            time.sleep(0.05)
        return True

    def _take(self) -> bool:
        from app.memory.source_ledger import ledger_path

        if not self._lock.acquire(blocking=False):
            return False
        file = None
        try:
            path = ledger_path("memory").with_name(f".{self._library}.turn.lock")
            path.parent.mkdir(parents=True, exist_ok=True)
            file = path.open("w")
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in NO_LOCKS:
                if file is not None:
                    file.close()
                self._lock.release()
                if isinstance(exc, BlockingIOError):    # another one has it
                    return False
                raise
            logger.error("library_store: other processes do not see the turn of %s",
                         self._library, exc_info=True)
        self._file = file
        return True

    def release(self) -> None:
        if self._file is not None:   # closing it frees the lock
            self._file.close()
            self._file = None
        self._lock.release()

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_error: object) -> None:
        self.release()


def text_turn(library: str) -> _Turn:
    """Let one change of a text and its file at a time into a library, from
    any process.

    Held from the duplicate check until the file is saved, and while a file is
    read in again. Otherwise the file of one version could end up beside the
    passages of another.

    Not to be taken on the event loop, which would then wait for itself:
    routes use ``in_turn`` or ``read_again`` of ``app.api.kb_dedup``. Taken
    before ``library_lock``, never after it, and not twice by one caller.
    """
    with _LOCKS_GUARD:
        return _TURNS.setdefault(library, _Turn(library))


class NothingToStore(ValueError):
    """A text with no passage long enough to be stored."""

    def __init__(self) -> None:
        super().__init__("The text is too short to store.")


@contextmanager
def saved_file(file: Path, text: str) -> Iterator[None]:
    """Save a text as ``file`` for the block, which stores its passages.

    The file comes first: a full disk, or a file that cannot be replaced, is
    noticed while nothing has changed. If the block fails, the file is again
    what it was before.
    """
    file.parent.mkdir(parents=True, exist_ok=True)
    # In a folder of its own, so that no file of the user is in the way.
    with tempfile.TemporaryDirectory(prefix=".saving-", dir=file.parent) as own:
        draft, earlier = Path(own, "new"), Path(own, "old")
        replaces = file.exists() or file.is_symlink()
        if replaces:
            shutil.copy2(file, earlier, follow_symlinks=False)
        draft.write_text(text, encoding="utf-8")
        if file.exists():
            shutil.copymode(file, draft)       # a private text stays private
        draft.replace(file)
        try:
            yield
        except BaseException:
            if replaces:
                earlier.replace(file)
            else:
                file.unlink(missing_ok=True)
            raise


def new_entry_id(prefix: str, author: str) -> str:
    """An id for a new entry. The time alone is not enough: the second entry of
    one second would count as stored already, and be lost."""
    now = datetime.now(timezone.utc)
    return f"{prefix}_{now:%Y%m%d_%H%M%S}_{author}_{uuid.uuid4().hex[:8]}"


def remove_file(folder: Path, filename: str) -> None:
    """Delete the file of a text. A name with a path in it has none here: the
    file it ends in belongs to another text."""
    if Path(filename).name == filename:
        (folder / filename).unlink(missing_ok=True)


def rows_now(kb: str, col: Any, ids: list[str]) -> dict[str, tuple[str, dict]]:
    """The text and labels of those of the passages that exist, also of what a
    worker process has written and the library does not have yet."""
    from app.memory.source_ledger import noted_rows, waiting_ids

    # First: a replay can end while the library is read.
    newer = set(waiting_ids(kb, col.name)).intersection(ids)
    stored: dict[str, tuple[str, dict] | None] = {}
    for start in range(0, len(ids), _BATCH):
        found = col.get(ids=ids[start:start + _BATCH],
                        include=["documents", "metadatas"]) or {}
        stored.update(zip(found.get("ids") or [], zip(
            found.get("documents") or [], found.get("metadatas") or [])))
    if _notes_itself(col):      # the gateway may just not have answered
        newer.update(name for name in ids if name not in stored)
    if newer:
        noted = noted_rows(kb, col.name, stored)
        stored.update({name: noted[name] for name in newer if name in noted})
    return {name: (stored[name][0], stored[name][1] or {})
            for name in ids if stored.get(name)}


def only_these_labels(
    col: Any, ids: list[str], metadatas: list[dict | None],
) -> list[dict | None]:
    """The labels to store the entries with, so that they have no others.

    ChromaDB adds the labels of a new version to those of the old one. One that
    the new version does not have goes when it is given as None.
    """
    if _notes_itself(col):      # the ledger replaces them
        return metadatas
    found = col.get(ids=ids, include=["metadatas"]) or {}
    there = dict(zip(found.get("ids") or [], found.get("metadatas") or []))
    return [{**dict.fromkeys(there.get(name) or {}), **(labels or {})} or None
            for name, labels in zip(ids, metadatas)]


def add_entry(kb: str, col: Any, entry_id: str, text: str, labels: dict) -> None:
    """Store a new entry. One that is there already keeps its labels, but is
    noted again: its deletion may have been noted and then failed."""
    from app.memory.chromadb_manager import embed

    embed(text)   # can take a while; once done it is remembered, and not in the lock
    with library_lock(kb):
        earlier = rows_now(kb, col, [entry_id]).get(entry_id)
        write_passages(kb, col, [entry_id], [text],
                       [(earlier[1] or None) if earlier else labels])


def put_entry(kb: str, col: Any, entry_id: str, text: str, labels: dict) -> None:
    """Store an entry, or the new version of one that is there already."""
    from app.memory.chromadb_manager import embed
    from app.memory.source_ledger import noted_rows

    embedding = embed(text)
    with library_lock(kb):
        stored = rows_now(kb, col, [entry_id])
        noted = {} if stored else noted_rows(kb, col.name)
        with _taken_back_if_it_fails(kb, col, [entry_id], stored, noted):
            if not _notes_itself(col):
                _note_changed(kb, col.name, [entry_id], [text], [labels])
            col.upsert(ids=[entry_id], documents=[text], embeddings=[embedding],
                       metadatas=only_these_labels(col, [entry_id], [labels]))


def write_passages(
    kb: str,
    col: Any,
    ids: list[str],
    passages: list[str],
    metadatas: list[dict],
) -> int:
    """Embed all passages, then store them and note them in the ledger.

    Embedding comes first for the whole text: if it fails, it raises before
    anything has been written. So it does if another text has one of the ids:
    whoever refers to that text by it would find this one.
    """
    def replace_nothing() -> list[str]:
        there = rows_now(kb, col, ids)
        taken = [name for name, passage in zip(ids, passages)
                 if name in there and there[name][0] != passage]
        if taken:
            raise ValueError(f"{kb}: nothing was stored, another text has the id "
                             + ", ".join(taken))
        return []

    return replace_passages(kb, col, replace_nothing, ids, passages, metadatas)


def replace_passages(
    kb: str,
    col: Any,
    find_old: Callable[[], list[str]],
    ids: list[str],
    passages: list[str],
    metadatas: list[dict],
) -> int:
    """Store the new passages, and only then remove the old ones.

    ``find_old`` returns the ids to replace. It is called after the embedding,
    which can take minutes, so that it sees what another upload has stored.
    """
    from app.memory.chromadb_manager import embed
    from app.memory.source_ledger import noted_rows

    if not (len(ids) == len(passages) == len(metadatas)):
        raise ValueError(
            f"ids ({len(ids)}), passages ({len(passages)}) and metadatas "
            f"({len(metadatas)}) must match"
        )
    embeddings = [embed(passage) for passage in passages]
    with library_lock(kb):
        kept = set(ids)
        old_ids = [old for old in dict.fromkeys(find_old()) if old not in kept]
        noted = noted_rows(kb, col.name)
        stored = rows_now(kb, col, [*ids, *old_ids])
        with _taken_back_if_it_fails(kb, col, [*ids, *old_ids], stored, noted):
            for start in range(0, len(ids), _BATCH):
                part = slice(start, start + _BATCH)
                rows = [] if _notes_itself(col) else _not_noted(
                    noted, ids[part], passages[part], metadatas[part])
                _note_changed(kb, col.name, *_columns(
                    row for row in rows if row[0] in noted))
                col.upsert(
                    ids=ids[part],
                    documents=passages[part],
                    metadatas=only_these_labels(col, ids[part], metadatas[part]),
                    embeddings=embeddings[part],
                )
                _note_added(kb, col.name, *_columns(
                    row for row in rows if row[0] not in noted))
            delete_passages(kb, col, lambda: old_ids)
    return len(ids)


@contextmanager
def _taken_back_if_it_fails(
    kb: str,
    col: Any,
    ids: list[str],
    stored: dict[str, tuple[str, dict]],
    noted: dict[str, tuple[str, dict] | None],
) -> Iterator[None]:
    """Store all passages of a text, or none. For the rest see `_take_back`."""
    try:
        yield
    except Exception:
        try:
            _take_back(kb, col, ids, stored, noted)
        except Exception:
            logger.exception("library_store: a part of a %s text that failed "
                             "could not be taken back", kb)
        raise


def _take_back(
    kb: str,
    col: Any,
    ids: list[str],
    stored: dict[str, tuple[str, dict]],
    noted: dict[str, tuple[str, dict] | None],
) -> None:
    """Make the passages what they were before a text that could not be stored
    as a whole: ``stored`` in the library, ``noted`` in the ledger."""
    from app.memory.chromadb_manager import embed
    from app.memory.source_ledger import noted_rows

    there = rows_now(kb, col, ids)
    if not _notes_itself(col):
        noted_now = noted_rows(kb, col.name)
        earlier = {name: stored.get(name) or noted.get(name) for name in ids}
        _note_changed(kb, col.name, *_columns(
            (name, *row) for name, row in earlier.items()
            if row and name in noted_now and noted_now[name] != row))
        _note_deleted(kb, col.name, [
            name for name, row in earlier.items() if not row and noted_now.get(name)])
    if new := [name for name in there if name not in stored]:
        col.delete(ids=new)
    changed = [(name, *row) for name, row in stored.items() if there.get(name) != row]
    embeddings = [embed(text) for _, text, _ in changed]
    for start in range(0, len(changed), _BATCH):
        part = slice(start, start + _BATCH)
        names, texts, labels = _columns(changed[part])
        col.upsert(ids=names, documents=texts, embeddings=embeddings[part],
                   metadatas=only_these_labels(col, names, labels))


def matching_ids(kb: str, col: Any, where: dict) -> list[str]:
    """Ids of the passages whose labels match ``where``, also of those that a
    worker process has written and the library does not have yet."""
    from app.memory.source_ledger import matches, waiting_ids

    newer = waiting_ids(kb, col.name)      # first, as in `rows_now`
    if _notes_itself(col):
        ids = col.ids_where(where)
    else:
        ids = (col.get(where=where, include=[]) or {}).get("ids") or []
    # Of these the library has the old labels.
    changed = rows_now(kb, col, newer)
    waiting = set(newer)
    return [*(name for name in ids if name not in waiting),
            *(name for name, row in changed.items() if matches(row[1], where))]


def matching_rows(kb: str, col: Any, where: dict) -> dict[str, tuple[str, dict]]:
    """The text and labels of the passages whose labels match ``where``, also
    of what a worker process has written and the library does not have yet."""
    from app.memory.source_ledger import matches

    return {
        name: row for name, row in rows_now(kb, col, matching_ids(kb, col, where)).items()
        if matches(row[1], where)
    }


def delete_passages(kb: str, col: Any, find: Callable[[], list[str]]) -> int:
    """Delete the passages whose ids ``find`` returns. Raises, and deletes
    nothing, if the ledger cannot note it: the next replay would bring them back.

    ``find`` is called while nobody else changes the library. Ids found before
    can by then be those of a new version that has some passages in common.
    """
    with library_lock(kb):
        ids = list(dict.fromkeys(find()))      # ChromaDB refuses an id given twice
        if not ids:
            return 0
        if not _notes_itself(col):
            _note_deleted(kb, col.name, ids)
        col.delete(ids=ids)
    return len(ids)


def update_labels(kb: str, col: Any, doc_ids: list[str], changes: dict) -> list[dict]:
    """Change some labels of the passages. Returns all labels of each one
    that exists. Raises if the ledger cannot note the change.

    A ledger replay takes the labels of an update as the complete set, so the
    complete set is what gets stored, not only the changed ones.
    """
    from app.memory.source_ledger import hook_collection_update

    updated: list[dict] = []
    for start in range(0, len(doc_ids), _BATCH):
        with library_lock(kb):
            rows = rows_now(kb, col, doc_ids[start:start + _BATCH])
            if not rows:
                continue
            ids = list(rows)
            labels = [{**old, **changes} for _, old in rows.values()]
            if not _notes_itself(col) and hook_collection_update(
                    kb, col.name, ids, metadatas=labels) < len(ids):
                raise _not_in_ledger(kb, "changed")
            col.update(ids=ids, metadatas=labels)
        updated += labels
    return updated


def empty_collection(kb: str, client: Any, col: Any) -> Any:
    """Empty a collection on the owner's request and return the new, empty one.

    Rows that are only in the ledger are marked deleted too, or the next
    replay would bring them back.
    """
    from app.memory.source_ledger import surviving_ids

    name = col.name
    with library_lock(kb):
        if _notes_itself(col):      # a worker process cannot drop it
            delete_passages(kb, col, lambda: matching_ids(kb, col, {}))
            return col
        ids = set((col.get(include=[]) or {}).get("ids") or [])
        ids.update(surviving_ids(kb, name))
        # Noted first: cut off in the middle, the texts are still there and
        # can be deleted again. The other way round they would come back.
        _note_deleted(kb, name, sorted(ids))
        client.delete_collection(name)
        return client.get_or_create_collection(name=name, metadata=dict(COSINE))


def _notes_itself(col: Any) -> bool:
    """Whether this is a worker process, whose writes all go to the ledger. A row
    noted beside them would not be marked as waiting for the gateway."""
    return hasattr(col, "ids_where")


def _not_noted(
    noted: dict[str, tuple[str, dict] | None],
    ids: list[str], passages: list[str], metadatas: list[dict],
) -> list[tuple[str, str, dict]]:
    """The passages that differ from what the ledger has in more than the time.

    The books are read again every day. Noting them all would fill the ledger.
    """
    def content(text: str, labels: dict | None) -> tuple[str, dict]:
        return text, {key: value for key, value in (labels or {}).items()
                      if value is not None and key != "ingested_at"}

    return [row for row in zip(ids, passages, metadatas)
            if not noted.get(row[0]) or content(*noted[row[0]]) != content(*row[1:])]


def _columns(
    rows: Iterable[tuple[str, str, dict]],
) -> tuple[list[str], list[str], list[dict]]:
    """Ids, texts and labels of the rows."""
    rows = list(rows)
    return [row[0] for row in rows], [row[1] for row in rows], [row[2] for row in rows]


def _note_added(
    kb: str, name: str, ids: list[str], passages: list[str], metadatas: list[dict],
) -> None:
    """Note stored passages that the ledger does not know. A gap is filled by
    the daily ledger bootstrap."""
    from app.memory.source_ledger import hook_collection_add

    noted = hook_collection_add(kb, name, ids, passages, metadatas) if ids else 0
    if noted < len(ids):
        logger.error("library_store: %d of %d %s passages not in ledger",
                     len(ids) - noted, len(ids), kb)


def _note_changed(
    kb: str, name: str, ids: list[str], passages: list[str], metadatas: list[dict],
) -> None:
    """Note passages before they are stored, or raise. The bootstrap leaves out
    those that the ledger has a version of: a rebuild would bring that back."""
    from app.memory.source_ledger import hook_collection_add

    if ids and hook_collection_add(kb, name, ids, passages, metadatas) < len(ids):
        raise _not_in_ledger(kb, "changed")


def _note_deleted(kb: str, name: str, ids: list[str]) -> None:
    from app.memory.source_ledger import hook_collection_delete

    if hook_collection_delete(kb, name, ids) < len(ids):
        raise _not_in_ledger(kb, "deleted")


def _not_in_ledger(kb: str, undone: str) -> RuntimeError:
    return RuntimeError(
        f"{kb}: nothing was {undone}, because the ledger could not be written")
