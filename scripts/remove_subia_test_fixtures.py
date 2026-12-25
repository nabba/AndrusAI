"""Remove test data that a test run once saved into the live SubIA self.

`_rich_kernel()` in tests/test_phase7_memory.py was saved into the live
kernel when the suite ran against a real workspace. The agents have since
carried its "investor memo" commitment as their own. This script removes
exactly what that fixture and its one test task left behind, and nothing
else:

  commitment c1, prediction p1, scene items s1 and s2, and the "done"
  entry its test task left first in the action log and in the pending
  episodes. That entry is only removed while the list has never been full:
  the test started with empty lists, so until the oldest entries start to
  drop off, the first one is the test's.

It shows what it would remove; --apply backs the file up next to the
original and saves the result with a continuity marker. Stop the gateway
first: a running one keeps its own copy and would write the data back.

    WORKSPACE_ROOT=/path/to/workspace python scripts/remove_subia_test_fixtures.py
    WORKSPACE_ROOT=/path/to/workspace python scripts/remove_subia_test_fixtures.py --apply
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.subia import persistence  # noqa: E402
from app.subia.kernel import SubjectivityKernel  # noqa: E402

# Where SubIALoop starts to drop the oldest entries.
_ACTION_LOG_LIMIT = 200
_PENDING_EPISODES_LIMIT = 100


@dataclass
class CleanupReport:
    """What was (or would be) removed, and where the original was kept."""
    removed: list[str] = field(default_factory=list)
    backup: Path | None = None


def _is_test_commitment(c: Any) -> bool:
    return (c.id, c.description, c.venture, c.created_at,
            c.related_wiki_pages) == (
        "c1", "investor memo", "archibal", "", ["archibal/memo.md"])


def _is_test_prediction(p: Any) -> bool:
    return (p.id, p.operation, p.confidence, p.prediction_error,
            p.created_at) == ("p1", "researcher:ingest", 0.7, 0.6, "")


def _is_test_scene_item(i: Any) -> bool:
    return (i.id, i.content_ref, i.summary) in (
        ("s1", "archibal/landscape.md", "Truepic Series C analysis"),
        ("s2", "kaicart/api.md", "KaiCart API constraints"))


def _drop(items: list, label: str, is_test: Callable[[Any], bool]) -> list[str]:
    """Remove matching items in place and return a label for each."""
    dropped = [f"{label} {item.id}" for item in items if is_test(item)]
    items[:] = [item for item in items if not is_test(item)]
    return dropped


def _drop_first_done(
    entries: list, label: str, key: str, limit: int,
) -> list[str]:
    if entries and len(entries) < limit and entries[0].get(key) == "done":
        del entries[0]
        return [f'{label} "done"']
    return []


def _remove_fixtures(kernel: SubjectivityKernel) -> list[str]:
    self_state = kernel.self_state
    removed = [
        *_drop(self_state.active_commitments, "commitment", _is_test_commitment),
        *_drop(kernel.predictions, "prediction", _is_test_prediction),
        *_drop(kernel.scene, "scene item", _is_test_scene_item),
    ]
    if removed:   # without the fixture, a first "done" is somebody's work
        removed += _drop_first_done(
            self_state.agency_log, "action", "summary", _ACTION_LOG_LIMIT)
        removed += _drop_first_done(
            kernel.consolidation_buffer.pending_episodes, "episode",
            "result_summary", _PENDING_EPISODES_LIMIT)
    return removed


def clean(*, apply: bool) -> CleanupReport:
    """Remove the leaked fixtures from paths.KERNEL_STATE.

    Raises RuntimeError, leaving the self as it was, when it is damaged, in
    use, or would not survive being loaded and saved unchanged. Nothing can
    save the self meanwhile, so the backup is always the uncleaned one.
    """
    save = apply and persistence.KERNEL_STATE.exists()
    with persistence._state_lock(write=save, required=True):
        return _clean(apply)


def _clean(apply: bool) -> CleanupReport:
    path = persistence.KERNEL_STATE
    continuity = persistence.verify_kernel_state()
    if continuity.status in ("absent", "broken"):
        raise RuntimeError(
            f"{path}: {continuity.status} {continuity.detail}".strip())

    match = persistence._FRONTMATTER_RE.match(path.read_text(encoding="utf-8"))
    saved = persistence._parse_frontmatter(match.group("yaml"))["kernel_payload"]
    kernel = persistence.load_kernel_state()
    if persistence._kernel_payload(kernel) != saved:
        raise RuntimeError(f"{path}: loading it would lose data; not touched")

    report = CleanupReport(removed=_remove_fixtures(kernel))
    if apply and report.removed:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        report.backup = path.with_name(f"{path.stem}.before-cleanup-{stamp}.md")
        shutil.copy2(path, report.backup)
        persistence.save_kernel_state(kernel)
    return report


def main() -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(
        description="Remove leaked test data from the live SubIA self.")
    parser.add_argument("--apply", action="store_true",
                        help="save the result (default: only show it)")
    args = parser.parse_args()
    try:
        report = clean(apply=args.apply)
    except RuntimeError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    print(f"File: {persistence.KERNEL_STATE}")
    if not report.removed:
        print("No test data found.")
        return 0
    print(("Removed: " if args.apply else "Would remove: ")
          + ", ".join(report.removed))
    print(f"Backup: {report.backup}" if report.backup
          else "Nothing changed. Run again with --apply to save.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
