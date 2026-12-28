"""deploy/scripts/backup.sh must not delete the last good copies.

It deleted every copy older than 30 days after each run, also when the run
had made no new one. A month of failed backups would have removed them all.
The script runs here in a temporary checkout with a stand-in for docker.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "scripts" / "backup.sh"
DAY = 24 * 3600

DOCKER = """#!/bin/bash
case "$*" in
  "compose version") ;;
  "compose ps -q "*) [ -e "$STATE/down" ] || echo container ;;
  *pg_dump*|*"database dump"*)
    ls workspace/backups/* >> "$STATE/seen"
    [ -e "$STATE/broken" ] && exit 1; echo data ;;
  *) ;;
esac
"""

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("python3") is None,
    reason="needs bash and python3")


@pytest.fixture
def checkout(tmp_path) -> SimpleNamespace:
    """A checkout with twelve old copies of each database."""
    script = tmp_path / "deploy" / "scripts" / "backup.sh"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT.read_text().replace("/tmp/", f"{tmp_path}/"))
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(DOCKER)
    docker.chmod(0o755)

    backups = tmp_path / "workspace" / "backups"
    for component in ("postgres", "neo4j"):
        (backups / component).mkdir(parents=True)
        for age in range(40, 52):
            copy = backups / component / f"{component}-{age}-days-old"
            copy.write_text("x")
            os.utime(copy, (time.time() - age * DAY,) * 2)

    def run(**env: str) -> int:
        return subprocess.run(
            ["bash", str(script)], capture_output=True, timeout=300, check=False,
            env={**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}",
                 "STATE": str(tmp_path), "BACKUP_SKIP_CHROMADB": "1", **env},
        ).returncode

    def copies(component: str) -> list[str]:
        return sorted(path.name for path in (backups / component).iterdir())

    return SimpleNamespace(run=run, copies=copies, state=tmp_path, backups=backups)


@pytest.mark.parametrize("trouble", ["down", "broken"])
def test_a_failed_run_deletes_nothing(checkout, trouble):
    (checkout.state / trouble).touch()

    assert checkout.run() == 1

    assert len(checkout.copies("postgres")) == 12
    assert len(checkout.copies("neo4j")) == 12


def test_a_good_run_keeps_the_newest_seven(checkout):
    assert checkout.run() == 0

    for component in ("postgres", "neo4j"):
        left = checkout.copies(component)
        assert len(left) == 7
        assert [name for name in left if name.endswith("-old")] == [
            f"{component}-{age}-days-old" for age in range(40, 46)]


def test_an_unfinished_copy_does_not_count_as_one(checkout):
    """It can still fail, and then there would be fewer than seven."""
    peer = checkout.backups / "postgres" / "postgres-of-another-run.sql.gz.part"
    peer.write_text("x")
    left_behind = checkout.backups / "postgres" / "postgres-stopped.sql.gz.part"
    left_behind.write_text("x")
    os.utime(left_behind, (time.time() - 40 * DAY,) * 2)

    assert checkout.run() == 0

    copies = checkout.copies("postgres")
    assert peer.name in copies and left_behind.name not in copies
    assert len([name for name in copies if not name.endswith(".part")]) == 7


def test_a_copy_gets_its_name_once_it_is_whole(checkout):
    assert checkout.run() == 0

    seen = (checkout.state / "seen").read_text().split()
    for component, ending in (("postgres", ".sql.gz"), ("neo4j", ".dump")):
        # Two runs of one second have files of their own.
        assert any(re.search(rf"{re.escape(ending)}\.\d+-\d+\.part$", name) for name in seen)
        new = [name for name in checkout.copies(component) if name.endswith(ending)]
        assert len(new) == 1


def test_recent_copies_stay_however_many_there_are(checkout):
    assert checkout.run(DB_BACKUP_RETENTION_DAYS="50") == 0
    # 40 to 50 days old, and the new one.
    assert len(checkout.copies("postgres")) == 12


def test_a_skipped_database_keeps_its_copies(checkout):
    assert checkout.run(BACKUP_SKIP_NEO4J="1") == 0
    assert len(checkout.copies("neo4j")) == 12
    assert len(checkout.copies("postgres")) == 7
