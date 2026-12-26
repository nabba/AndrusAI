"""
subia.memory.episode_store — file-backed store for SubIA episodes.

One append-only JSONL file per memory tier. It offers the client interface
the consolidator and DualTierMemoryAccess expect (add / get / update /
search), returns the record unchanged, and raises when a write fails, so a
lost memory is visible to the caller.

An update appends a newer row with the same id; the newest row wins. Reads
scan the file, which suits inspection and idle jobs, not per-request lookups.

Infrastructure-level. Not agent-modifiable.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from pathlib import Path

from app.safe_io import safe_append

logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"\w{3,}")

# Words DualTierMemoryAccess uses to ask for episodes in general. Episodes do
# not contain them, so treating them as a topic would find nothing.
_GENERAL_WORDS = frozenset({"recent", "experiences", "around", "days"})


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
