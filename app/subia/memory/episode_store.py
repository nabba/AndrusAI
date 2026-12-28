"""
subia.memory.episode_store — file-backed store for SubIA episodes.

One append-only JSONL file per memory tier. It offers the client interface
the consolidator and DualTierMemoryAccess expect (add / get / update /
search), plus a search by likeness for the reminders of Step 1. It returns
the record unchanged, and raises when a write fails, so a lost memory is
visible to the caller.

An update appends a newer row with the same id; the newest row wins. Reads
scan the file. That suits inspection, idle jobs and the small curated tier;
the full tier must not be searched on every request.

Infrastructure-level. Not agent-modifiable.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import Future
from pathlib import Path

from app.safe_io import safe_append

logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"\w{3,}")

# Words DualTierMemoryAccess uses to ask for episodes in general. Episodes do
# not contain them, so treating them as a topic would find nothing.
_GENERAL_WORDS = frozenset({"recent", "experiences", "around", "days"})


# How many of the newest episodes a search by likeness compares.
_SIMILAR_WINDOW = 200

# A search by likeness runs while a user waits, so it may take this long. When
# it was too slow, the next ones give up at once for a while.
_PATIENCE_SECONDS = 1.0
_REST_SECONDS = 60.0

# A task is compared, and stored, by its opening characters.
_TASK_CHARS = 200


def task_opening(task: object) -> str:
    """The part of a task that is stored and compared, on one line."""
    return " ".join(str(task or "").split())[:_TASK_CHARS]


def current_project() -> str:
    """The id of the project that is being worked on, or "" when not known."""
    from app.project_context import resolve_current_project_id

    return str(resolve_current_project_id() or "")


def append_jsonl(path: Path, record: dict) -> None:
    """Append one record durably, starting on a fresh line even when an
    earlier write was cut off part-way. Raises OSError when it cannot write.
    """
    line = json.dumps(record, default=str, separators=(",", ":"))
    safe_append(path, line if _ends_with_newline(path) else "\n" + line)


def _ends_with_newline(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            if handle.seek(0, 2) == 0:
                return True
            handle.seek(-1, 2)
            return handle.read(1) == b"\n"
    except FileNotFoundError:
        return True


class EpisodeStore:
    """Memory client for one tier of episodes."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._rest_until = 0.0
        self._late: list[threading.Thread] = []   # what took too long to embed

    def add(self, record: dict) -> str:
        """Store a record and return its id. Raises OSError on failure."""
        record_id = uuid.uuid4().hex
        with self._lock:
            append_jsonl(self.path, {**record, "id": record_id})
        return record_id

    def get(self, record_id: str) -> dict | None:
        """Return the newest version of a record, or None."""
        return self._load().get(record_id)

    def update(self, record_id: str, record: dict) -> None:
        """Supersede a record. Raises KeyError when the id is unknown."""
        with self._lock:
            if record_id not in self._load():
                raise KeyError(record_id)
            append_jsonl(self.path, {**record, "id": record_id})

    def search(self, query: str, limit: int = 10) -> list[dict]:
        """Return records sharing words with the query, best match first and
        newer first among equals. A query without a topic, such as
        "recent experiences" or "", returns the newest records.
        """
        wanted = _words(query) - _GENERAL_WORDS
        scored = [
            (len(wanted & _record_words(record)), index, record)
            for index, record in enumerate(self._load().values())
        ]
        if wanted:
            scored = [entry for entry in scored if entry[0] > 0]
        scored.sort(key=lambda entry: entry[:2], reverse=True)
        return [record for _, _, record in scored[:max(0, int(limit))]]

    def search_similar(self, task: str, limit: int = 10) -> list[dict]:
        """Return the episodes whose task means most nearly the same as
        `task`, closest first, each with its `similarity_score` (cosine).

        Only those of the current project: what was learned for one venture
        must not reach the agents of another. So none are returned when the
        project is not known, and those without a project are skipped, like
        those without a task.

        Raises when the texts cannot be embedded in time, so that "nothing
        similar" and "could not look" stay apart.
        """
        project = current_project()
        if not project:
            logger.warning("episode_store: current project unknown, no episodes offered")
            return []
        task = task_opening(task)
        episodes = [
            record for record in self._load().values()
            if task_opening(record.get("task")) and record.get("project") == project
        ][-_SIMILAR_WINDOW:]
        if not task or not episodes:
            return []

        from app.utils.hash_embedding import cosine

        wanted, *known = self._embed(
            [task, *(task_opening(record["task"]) for record in episodes)])
        scored = [
            {**record, "similarity_score": round(cosine(wanted, vector), 4)}
            for record, vector in zip(episodes, known)
        ]
        scored.sort(key=lambda record: record["similarity_score"], reverse=True)
        return scored[:max(0, int(limit))]

    def _embed(self, texts: list[str]) -> list[list[float]]:
        """Embed texts, or raise TimeoutError when that takes too long.

        The model may hang, or have hundreds of texts to do when its cache is
        lost. The work goes on in the background and fills that cache, so a
        later search finds it done.
        """
        from app.memory.chromadb_manager import embed

        self._late = [thread for thread in self._late if thread.is_alive()]
        if self._late or time.monotonic() < self._rest_until:
            raise TimeoutError("embedding was too slow a moment ago")
        vectors: Future = Future()

        def work() -> None:
            try:
                vectors.set_result([embed(text) for text in texts])
            except Exception as exc:
                vectors.set_exception(exc)

        thread = threading.Thread(target=work, name="episode-embed", daemon=True)
        thread.start()
        try:
            return vectors.result(timeout=_PATIENCE_SECONDS)
        except TimeoutError:
            self._late.append(thread)
            self._rest_until = time.monotonic() + _REST_SECONDS
            raise

    def count(self) -> int:
        """Return how many distinct records are stored."""
        return len(self._load())

    def _load(self) -> dict[str, dict]:
        records: dict[str, dict] = {}
        unreadable = 0
        with self._lock:
            if not self.path.exists():
                return records
            with self.path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                        records[record["id"]] = record
                    except (ValueError, KeyError, TypeError):
                        unreadable += 1
        if unreadable:
            logger.warning("episode_store: skipped %d unreadable line(s) in %s",
                           unreadable, self.path.name)
        return records


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _record_words(record: dict) -> set[str]:
    return _words(json.dumps(record, default=str, ensure_ascii=False))
