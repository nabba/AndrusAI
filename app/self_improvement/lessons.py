"""Which of the lessons in the libraries may be used in an answer.

A lesson that waits for approval, was replaced or was withdrawn is not for use.
Those of transfer memory reach a prompt only through its own retriever, which
knows the project and what is switched on.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from app.transfer_memory.types import TransferScope

logger = logging.getLogger(__name__)

# What has no such labels (research, a journal entry) passes `$nin`.
_FREE_TO_USE = (
    {"status": {"$nin": ["shadow", "superseded", "archived"]}},
    {"transfer_scope": {"$nin": [scope.value for scope in TransferScope]}},
)


def free_to_use(where: dict | None = None) -> dict:
    """The filter for a search in the libraries, on top of ``where``."""
    return {"$and": [*([where] if where else []), *_FREE_TO_USE]}


def best_current(search: Callable[[int], list[dict]], n: int) -> list[dict]:
    """The best ``n`` hits without outdated lessons. ``search`` returns the best
    hits, as many as it is asked for if there are so many."""
    asked = n
    while True:
        hits = search(asked)
        kept = without_outdated(hits)
        if len(kept) >= n or len(hits) < asked:
            return kept[:n]
        asked *= 2      # outdated ones took the places


def without_outdated(hits: list[dict]) -> list[dict]:
    """Leave out lessons that were replaced or withdrawn. Of that the passage of
    a lesson often knows nothing: the status in the index has to be the same.
    Those that the index does not have are left out too."""
    hits = [hit for hit in hits
            if (hit.get("metadata") or {}).get("status") not in ("superseded", "archived")]

    def lesson(hit: dict) -> str:
        return (hit.get("metadata") or {}).get("skill_record_id") or ""

    lessons = sorted({lesson(hit) for hit in hits} - {""})
    if not lessons:
        return hits
    try:
        from app.self_improvement.integrator import lesson_statuses
        statuses = lesson_statuses(lessons)
    except Exception:
        logger.warning("Lessons are left out, their index cannot be read", exc_info=True)
        statuses = {}
    return [hit for hit in hits if not lesson(hit)
            or statuses.get(lesson(hit)) == hit["metadata"].get("status")]
