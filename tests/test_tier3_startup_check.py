"""The Tier-3 check at start-up, from recording the baseline to its effect.

The deploy script records the approved fingerprints of the protected files,
``SafetyGuardian`` compares them at start-up, and ``ModificationEngine`` stays
off unless they match. These tests walk that whole path in a throwaway git
repository: the real baseline script and the real deploy script run, only
Docker, the watchdog and Signal are replaced.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import app.safety_guardian as sg
from app.modification_engine import ModificationEngine

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE = "app/.tier3_baseline.json"
PROTECTED = ["app/evaluator.py", "app/limits.py", "app/safety_guardian.py"]
OWNER = "+3720000000"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")


# ── Helpers ───────────────────────────────────────────────────────────────

def _load_script() -> types.ModuleType:
    path = REPO_ROOT / "scripts" / "tier3_baseline.py"
    spec = importlib.util.spec_from_file_location("_test_tier3_baseline", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load_script()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True,
    )


class FakeSignal:
    """Stands in for SignalClient. Never sends anything."""

    def __init__(self, result: int | None = 1, error: Exception | None = None) -> None:
        self.messages: list[str] = []
        self.result = result
        self.error = error

    def _send_sync(self, recipient: str, text: str, attachments=None) -> int | None:
        assert recipient == OWNER
        if self.error:
            raise self.error
        self.messages.append(text)
        return self.result


class Host:
    """A checkout on the operator's Mac, with ``main`` already on origin."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"

    def create(self) -> None:
        (self.repo / "app").mkdir(parents=True)
        _git(self.repo, "init", "-q", "--bare", "../origin.git")
        _git(self.repo, "init", "-q")
        _git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        _git(self.repo, "remote", "add", "origin", "../origin.git")
        self.protect(PROTECTED)
        self.write("app/evaluator.py", "PASS_MARK = 0.9\n")
        self.write("app/limits.py", "MAX = 5\n")
        self.write("app/other.py", "x = 1\n")
        self.merge()

    def protect(self, files: list[str]) -> None:
        self.write("app/safety_guardian.py", f"TIER3_FILES = {files!r}\n")

    def write(self, path: str, content: str) -> None:
        (self.repo / path).write_text(content)

    def commit(self) -> None:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "change")

    def merge(self) -> None:
        """Commit everything and get it into main on origin."""
        self.commit()
        _git(self.repo, "push", "-q", "origin", "main")

    def record(self, *args: str) -> int:
        """Run the baseline step of a deploy."""
        return script.main(list(args), repo=self.repo)

    @property
    def baseline(self) -> Path:
        return self.repo / BASELINE


@pytest.fixture(scope="module")
def new_host(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The starting point of every test, made once because git is slow to set up."""
    root = tmp_path_factory.mktemp("host")
    Host(root).create()
    return root


@pytest.fixture
def host(tmp_path: Path, new_host: Path) -> Host:
    shutil.copytree(new_host, tmp_path, dirs_exist_ok=True)
    return Host(tmp_path)


@pytest.fixture
def signal(monkeypatch: pytest.MonkeyPatch) -> FakeSignal:
    """Route every alert to a fake, including ones from a guardian without a client."""
    fake = FakeSignal()
    config = types.ModuleType("app.config")
    config.get_settings = lambda: types.SimpleNamespace(signal_owner_number=OWNER)
    client = types.ModuleType("app.signal_client")
    client.SignalClient = lambda: fake
    monkeypatch.setitem(sys.modules, "app.config", config)
    monkeypatch.setitem(sys.modules, "app.signal_client", client)
    monkeypatch.setattr(sg, "_reported", None)
    return fake


@pytest.fixture
def start(tmp_path: Path, host: Host, signal: FakeSignal,
          monkeypatch: pytest.MonkeyPatch):
    """Build an image from the checkout and run the start-up check in it."""
    count = 0

    def _start() -> bool:
        nonlocal count
        count += 1
        image = tmp_path / f"image{count}"
        shutil.copytree(host.repo / "app", image / "app")
        source = (image / "app/safety_guardian.py").read_text()
        monkeypatch.setattr(sg, "_APP_ROOT", image)
        monkeypatch.setattr(sg, "TIER3_FILES", script.parse_protected_files(source))
        monkeypatch.setattr(sg, "_reported", None)
        signal.messages.clear()
        return sg.SafetyGuardian("", None, signal_client=signal).enforce_tier_boundaries()

    return _start


# ── The four cases the check was built for ────────────────────────────────

def test_clean_start(host: Host, start, signal: FakeSignal) -> None:
    assert host.record() == 0
    assert start() is True
    assert signal.messages == []


def test_changed_file_is_reported(host: Host, start, signal: FakeSignal) -> None:
    host.record()
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    assert start() is False
    assert len(signal.messages) == 1
    assert "integrity violation" in signal.messages[0]
    assert "app/evaluator.py" in signal.messages[0]
    assert "app/limits.py" not in signal.messages[0]


def test_first_start_without_a_baseline(host: Host, start, signal: FakeSignal) -> None:
    assert start() is False
    assert len(signal.messages) == 1
    assert "not verified" in signal.messages[0]
    assert "violation" not in signal.messages[0]
    # It must not adopt what it found, or the next start would pass.
    assert not (sg._APP_ROOT / BASELINE).exists()
    assert start() is False


def test_refresh_after_an_approved_deployment(host: Host, start, signal: FakeSignal) -> None:
    host.record()
    assert start() is True
    host.write("app/evaluator.py", "PASS_MARK = 0.95\n")
    host.merge()
    assert host.record() == 0
    assert start() is True
    assert signal.messages == []


# ── What else counts as changed, or as not verified ───────────────────────

def test_deleted_file_is_reported(host: Host, start, signal: FakeSignal) -> None:
    host.record()
    (host.repo / "app/limits.py").unlink()
    assert start() is False
    assert "app/limits.py" in signal.messages[0]


@pytest.mark.parametrize("files", [PROTECTED[1:], [*PROTECTED, "app/other.py"]])
def test_edited_list_is_reported(host: Host, start, signal: FakeSignal, files) -> None:
    """Shortening the list must not hide a change to the file taken off it."""
    host.record()
    host.protect(files)
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    assert start() is False
    assert "app/safety_guardian.py" in signal.messages[0]
    assert "app/evaluator.py" in signal.messages[0]


def test_approved_removal_from_the_list_is_no_alarm(host: Host, start,
                                                    signal: FakeSignal) -> None:
    host.record()
    host.protect(PROTECTED[1:])
    (host.repo / "app/evaluator.py").unlink()
    host.merge()
    host.record()
    assert start() is True
    assert signal.messages == []


@pytest.mark.parametrize("content", [
    b"", b"not json", b"\xff\xfe", b"[]", b"{}", b'{"files": {}}', b'{"files": ["a"]}',
])
def test_unusable_baseline_is_not_verified(host: Host, start, signal: FakeSignal,
                                           content: bytes) -> None:
    host.baseline.write_bytes(content)
    assert start() is False
    assert "not verified" in signal.messages[0]
    assert "violation" not in signal.messages[0]
    assert (sg._APP_ROOT / BASELINE).read_bytes() == content


def test_check_never_raises(monkeypatch: pytest.MonkeyPatch, host: Host, start) -> None:
    host.record()

    def broken(path: Path) -> str:
        raise PermissionError(path)

    monkeypatch.setattr(sg, "_file_digest", broken)
    assert start() is False


# ── Telling the owner ─────────────────────────────────────────────────────

def test_each_outcome_is_reported_once(host: Host, start, signal: FakeSignal) -> None:
    host.record()
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    start()
    guardian = sg.SafetyGuardian("", None)
    assert guardian.enforce_tier_boundaries() is False
    assert len(signal.messages) == 1
    # A further change is news.
    (sg._APP_ROOT / "app/limits.py").write_text("MAX = 500\n")
    assert guardian.enforce_tier_boundaries() is False
    assert len(signal.messages) == 2


@pytest.mark.parametrize("failure", [{"result": None}, {"error": OSError("down")}])
def test_undelivered_alert_is_logged_and_retried(host: Host, start, signal: FakeSignal,
                                                 caplog, failure: dict) -> None:
    host.record()
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    vars(signal).update(failure)
    assert start() is False
    assert "integrity alert" in caplog.text
    signal.messages.clear()
    vars(signal).update(result=1, error=None)
    assert sg.SafetyGuardian("", None).enforce_tier_boundaries() is False
    assert len(signal.messages) == 1


# ── The effect on the modification engine ─────────────────────────────────

class FakeFeedback:
    def __init__(self) -> None:
        self.asked = 0

    def get_triggered_patterns(self) -> list[dict]:
        self.asked += 1
        return []


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> ModificationEngine:
    import app
    scheduler = types.ModuleType("app.idle_scheduler")
    scheduler.should_yield = lambda: False
    monkeypatch.setitem(sys.modules, "app.idle_scheduler", scheduler)
    monkeypatch.setattr(app, "idle_scheduler", scheduler, raising=False)
    engine = ModificationEngine("", None, FakeFeedback())
    engine.queries = []
    engine._execute = lambda query, params=None: engine.queries.append(query) or []
    return engine


def test_engine_runs_when_verified(host: Host, start, engine) -> None:
    host.record()
    assert start() is True
    engine.process_triggered_patterns()
    assert engine._feedback.asked == 1
    engine.approve_tier2("abc")
    assert len(engine.queries) == 1


def test_engine_is_off_after_a_change(host: Host, start, engine) -> None:
    host.record()
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    assert start() is False
    assert engine.process_triggered_patterns() == []
    assert engine.approve_tier2("abc") is False
    assert engine._feedback.asked == 0
    assert engine.queries == []


def test_engine_notices_a_change_after_start_up(host: Host, start, engine,
                                                signal: FakeSignal) -> None:
    host.record()
    assert start() is True
    (sg._APP_ROOT / "app/evaluator.py").write_text("PASS_MARK = 0.1\n")
    engine.process_triggered_patterns()
    assert engine._feedback.asked == 0
    assert "app/evaluator.py" in signal.messages[0]


def test_engine_is_off_without_a_baseline_or_if_the_check_crashes(
        start, engine, monkeypatch: pytest.MonkeyPatch) -> None:
    start()
    engine.process_triggered_patterns()

    def crash(self) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(sg.SafetyGuardian, "enforce_tier_boundaries", crash)
    engine.process_triggered_patterns()
    assert engine._feedback.asked == 0


# ── Recording the baseline: only merged code, or an operator's own word ───

def test_uncommitted_edit_is_never_approved(host: Host, start, capsys) -> None:
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    assert host.record() == 0
    assert "app/evaluator.py" in capsys.readouterr().err
    assert start() is False


def test_unmerged_commit_gets_no_baseline(host: Host, start, capsys) -> None:
    host.record()
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    host.commit()
    assert host.record() == 1
    assert "not merged into main" in capsys.readouterr().err
    assert not host.baseline.exists(), "an outdated baseline was left behind"
    assert start() is False


def test_listed_file_missing_from_the_commit_gets_no_baseline(host: Host) -> None:
    host.protect([*PROTECTED, "app/gone.py"])
    host.merge()
    assert host.record() == 1
    assert not host.baseline.exists()


def test_override_needs_a_terminal(host: Host) -> None:
    """The deploy poller, the webhook and CI have no terminal to type into."""
    host.write("app/evaluator.py", "PASS_MARK = 0.8\n")
    (host.repo / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts/tier3_baseline.py", host.repo / "scripts")
    result = subprocess.run(
        [sys.executable, str(host.repo / "scripts/tier3_baseline.py"), "--approve-unmerged"],
        input=script.APPROVAL_PHRASE + "\n", capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 1
    assert "interactive terminal" in result.stderr
    assert not host.baseline.exists()


@pytest.mark.parametrize("typed, approved", [
    (script.APPROVAL_PHRASE, True), ("yes", False), ("", False),
])
def test_override_needs_the_phrase(host: Host, start, monkeypatch: pytest.MonkeyPatch,
                                   capsys, typed: str, approved: bool) -> None:
    host.write("app/evaluator.py", "PASS_MARK = 0.8\n")
    host.protect(["app/evaluator.py", "app/safety_guardian.py"])
    host.commit()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": typed)
    assert host.record("--approve-unmerged") == (0 if approved else 1)
    shown = capsys.readouterr().out
    assert "app/evaluator.py" in shown
    assert "app/limits.py (no longer protected)" in shown
    assert start() is approved
    if approved:
        assert json.loads(host.baseline.read_text())["source"] == "operator"


# ── The deploy script ─────────────────────────────────────────────────────

def _prepare_deploy(host: Host, tmp_path: Path) -> dict:
    """Install the real deploy script with a stand-in for Docker.

    Returns the arguments for ``subprocess`` that every run has in common.
    """
    scripts = host.repo / "scripts"
    scripts.mkdir()
    for name in ("deploy_gateway.sh", "tier3_baseline.py"):
        shutil.copy(REPO_ROOT / "scripts" / name, scripts)
    tools = tmp_path / "bin"
    tools.mkdir()
    # "docker compose up" keeps what the image would have received. While the
    # file "hold" exists, the build has started but not read the folder yet.
    (tools / "docker").write_text(f"""#!/bin/sh
[ "$2" = up ] || exit 0
echo build >> "{tmp_path}/built"
while [ -e "{tmp_path}/hold" ]; do sleep 0.1; done
cp "{host.baseline}" "{tmp_path}/shipped.json" 2>/dev/null && echo ok >> "{tmp_path}/shipped"
exit 0
""")
    (tools / "docker").chmod(0o755)
    (tools / "python3").symlink_to(sys.executable)
    return {
        "args": ["bash", str(scripts / "deploy_gateway.sh"), "--no-pull", "--skip-watchdog"],
        "env": {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
        "stdin": subprocess.DEVNULL,
        "text": True,
    }


def _deploy(host: Host, tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    """Run one deploy to its end."""
    run = _prepare_deploy(host, tmp_path)
    run["args"] += args
    return subprocess.run(**run, capture_output=True, timeout=120)


def _wait_for(path: Path, text: str) -> None:
    """Wait until a file contains ``text``."""
    deadline = time.monotonic() + 120
    while not (path.exists() and text in path.read_text()):
        assert time.monotonic() < deadline, f"no {text!r} in {path.name}"
        time.sleep(0.1)


def test_deploy_ships_the_baseline_and_cleans_up(host: Host, tmp_path: Path) -> None:
    result = _deploy(host, tmp_path)
    assert result.returncode == 0, result.stderr
    shipped = json.loads((tmp_path / "shipped.json").read_text())
    assert sorted(shipped["files"]) == sorted(PROTECTED)
    assert not host.baseline.exists()


def test_deploy_goes_on_without_a_baseline(host: Host, tmp_path: Path) -> None:
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    host.commit()
    host.baseline.write_text("left over from an earlier build")
    result = _deploy(host, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "deploying without a baseline" in result.stderr
    assert (tmp_path / "built").exists()
    assert not (tmp_path / "shipped.json").exists()


def test_deploy_stops_if_the_override_is_refused(host: Host, tmp_path: Path) -> None:
    host.write("app/evaluator.py", "PASS_MARK = 0.1\n")
    result = _deploy(host, tmp_path, "--approve-unmerged")
    assert result.returncode != 0
    assert not (tmp_path / "built").exists()


def test_second_deploy_waits_for_the_first(host: Host, tmp_path: Path) -> None:
    run = _prepare_deploy(host, tmp_path)
    hold = tmp_path / "hold"
    hold.touch()
    logs = [tmp_path / "first.log", tmp_path / "second.log"]
    deploys = []
    try:
        with logs[0].open("w") as first, logs[1].open("w") as second:
            deploys.append(subprocess.Popen(**run, stdout=first, stderr=first))
            _wait_for(tmp_path / "built", "build")
            deploys.append(subprocess.Popen(**run, stdout=second, stderr=second))
            _wait_for(logs[1], "another deploy")

        # A third that may not wait gives up and leaves the first one alone.
        impatient = {**run, "env": {**run["env"], "DEPLOY_LOCK_TIMEOUT_SECONDS": "0"}}
        third = subprocess.run(**impatient, capture_output=True, timeout=120)
        assert third.returncode != 0 and "still running" in third.stderr
        assert host.baseline.exists()

        hold.unlink()
        assert [deploy.wait(timeout=120) for deploy in deploys] == [0, 0]
    finally:
        hold.unlink(missing_ok=True)
        for deploy in deploys:
            deploy.kill()
            deploy.wait()
    assert (tmp_path / "built").read_text().split() == ["build"] * 2
    assert (tmp_path / "shipped").read_text().split() == ["ok"] * 2
    assert not host.baseline.exists()


# ── The real repository ───────────────────────────────────────────────────

def test_script_reads_the_same_list_as_the_gateway() -> None:
    source = (REPO_ROOT / "app/safety_guardian.py").read_text()
    assert script.parse_protected_files(source) == sorted(set(sg.TIER3_FILES))
    assert script.BASELINE_FILE == sg._BASELINE_FILE == BASELINE


def test_the_check_protects_itself() -> None:
    from app.auto_deployer import ProtectionTier, get_protection_tier
    watched = {"app/main.py", "app/modification_engine.py", "app/safety_guardian.py",
               "scripts/tier3_baseline.py", "scripts/deploy_gateway.sh"}
    assert watched <= set(sg.TIER3_FILES)
    for path in (*watched, BASELINE):
        assert get_protection_tier(path) is ProtectionTier.IMMUTABLE, path


def test_nothing_in_the_app_can_record_or_approve() -> None:
    """Refreshing the baseline is a step for the host, never for agent code."""
    pattern = re.compile(r"tier3_baseline|approve-unmerged")
    users = {str(p.relative_to(REPO_ROOT)) for p in (REPO_ROOT / "app").rglob("*.py")
             if pattern.search(p.read_text(encoding="utf-8", errors="ignore"))}
    assert users == {"app/safety_guardian.py", "app/auto_deployer.py"}
    for name in ("deploy_poller.py", "deploy_webhook.py"):
        assert "approve-unmerged" not in (REPO_ROOT / "scripts" / name).read_text()


@pytest.mark.skipif(not (REPO_ROOT / ".gitignore").exists(),
                    reason="the image does not contain the repository's dotfiles")
def test_baseline_is_ignored_by_git_but_not_by_docker() -> None:
    assert BASELINE in (REPO_ROOT / ".gitignore").read_text().splitlines()
    assert "tier3_baseline" not in (REPO_ROOT / ".dockerignore").read_text()


def test_start_up_runs_the_check_before_background_work() -> None:
    """``app.main`` needs the full gateway to import, so read its source."""
    tree = ast.parse((REPO_ROOT / "app/main.py").read_text(encoding="utf-8"))
    lifespan = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    used = {ast.unparse(n): n.lineno for n in ast.walk(lifespan)
            if isinstance(n, ast.Attribute)}
    check = used["_guardian.enforce_tier_boundaries"]
    assert check < used["idle_scheduler.start"]
