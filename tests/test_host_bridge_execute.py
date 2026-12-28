"""Tests for the host bridge's /execute endpoint and the owner's approval.

No command runs and no message is sent: ``subprocess.run`` and the Signal call
are both replaced.
"""
from __future__ import annotations

import errno
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "host_bridge" / "main.py").exists():
    pytest.skip("the bridge runs on the Mac, not in a container", allow_module_level=True)
OWNER = "+15550001111"
SCRIPTS = REPO / "host_bridge" / "scripts"


class Bridge:
    """The bridge app with fake capabilities, a fake runner and a fake Signal."""

    def __init__(self, module: types.ModuleType, allowed: Path) -> None:
        self.module = module
        self.client = TestClient(module.app)
        self.allowed = allowed
        self.runs: list[dict] = []
        self.messages: list[str] = []
        self.reply: bool | None = None  # what the owner answers; None = silence
        self.commit_files = ["app/tools/new_tool.py"]
        self.staged = "100644 0123 0\tapp/tools/new_tool.py\n"
        self.git_queries: list[tuple[str, ...]] = []

    def git_output(self, *args: str) -> str:
        """Stand in for the bridge's own read-only git queries."""
        self.git_queries.append(args)
        return "\0".join(self.commit_files) if args[0] == "diff-tree" else self.staged

    def execute(self, agent: str, command: list[str], **body):
        return self.client.post(
            "/execute", json={"command": command, **body},
            headers={"X-Capability-Token": f"test-{agent}"},
        )

    def respond(self, approval_id: str, approved: bool = True, sender: str = OWNER,
                secret: str | None = None):
        if secret is None:
            secret = self.module.approval_secret()
        return self.client.post(
            "/approval/respond",
            json={"approval_id": approval_id, "approved": approved, "sender": sender},
            headers={"X-Approval-Secret": secret},
        )


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bridge:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SIGNAL_OWNER_NUMBER", OWNER)
    spec = importlib.util.spec_from_file_location(
        "host_bridge_under_test", REPO / "host_bridge" / "main.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)

    allowed = (tmp_path / "allowed").resolve()
    allowed.mkdir()
    for agent, paths in {
        "coder": [f"{allowed}/*"],
        "self_improver": [f"{allowed}/*"],
        "commander": [f"{allowed}/*"],
        "pim": [f"{allowed}/*"],
        "change_requests": [f"{REPO}/*"],
        "system_state": [f"{REPO}/*"],
    }.items():
        module._capabilities[f"test-{agent}"] = module.Capability(
            agent_id=agent, token=f"test-{agent}",
            allowed_actions=["execute", "filesystem.write"], allowed_paths=paths,
            blocked_paths=[f"{REPO}/host_bridge/*", f"{allowed}/secret/*"],
            risk_ceiling="critical" if agent == "commander" else "high",
            max_requests_per_minute=1000,
        )

    b = Bridge(module, allowed)

    def fake_run(command, **kwargs):
        cwd = Path(kwargs.get("cwd", REPO))
        b.runs.append({"command": command, "cwd": cwd, "env": kwargs.get("env"),
                       "contents": list(cwd.iterdir()) if cwd != REPO else None})
        return subprocess.CompletedProcess(command, 0, stdout="done", stderr="")

    def fake_send(message: str) -> bool:
        b.messages.append(message)
        if b.reply is not None:
            word = "yes" if b.reply else "no"
            approval_id = re.search(rf"Reply '(\w{{8}}) {word}'", message).group(1)
            assert b.respond(approval_id, b.reply).json() == {"status": "recorded"}
        return True

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "_send_to_owner", fake_send)
    monkeypatch.setattr(module, "_git_output", b.git_output)
    monkeypatch.setattr(module, "REFUSAL_PAUSE_S", 0)
    monkeypatch.setattr(Path, "is_file", lambda self: self.name != "folder")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(module.tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setattr(module, "APPROVAL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(module, "APPROVAL_POLL_S", 0.01)
    return b


# ── Listed commands run without asking ───────────────────────────────────────

BRANCH = "auto/change_0123456789ab"

LAND_CHANGE = [
    ["git", "fetch", "origin", "main"],
    ["git", "checkout", "main"],
    ["git", "reset", "--hard", "origin/main"],
    ["git", "checkout", "-B", BRANCH],
    ["git", "checkout", "-B", "auto/revert_0123456789ab"],
    ["git", "add", "app/tools/new_tool.py"],
    ["git", "commit", "-m", "Any text; rm -rf / $(shutdown)\nis only a message"],
    ["git", "revert", "--no-edit", "0123456789abcdef"],
    ["git", "rev-parse", "HEAD"],
    ["git", "push", "-u", "origin", BRANCH],
    ["gh", "pr", "create", "--base", "main", "--head", BRANCH, "--title", "--t", "--body", "b"],
]


@pytest.mark.parametrize("command", LAND_CHANGE, ids=lambda c: " ".join(c[:3]))
def test_allowed_command_runs_without_asking(bridge: Bridge, command: list[str]) -> None:
    response = bridge.execute("change_requests", command, working_dir=str(REPO))
    assert response.status_code == 200, response.text
    assert response.json() == {"stdout": "done", "stderr": "", "returncode": 0}
    if command[1] == "revert":
        command = ["git", "revert", "--no-edit", "-X", "no-renames", command[-1]]
    assert [(r["command"], r["cwd"]) for r in bridge.runs] == [(command, REPO)]
    assert bridge.messages == []


def test_gh_version_runs_in_an_empty_folder(bridge: Bridge) -> None:
    response = bridge.execute("change_requests", ["gh", "--version"], working_dir="/")
    assert response.status_code == 200
    run = bridge.runs[0]
    assert run["contents"] == []
    assert bridge.module.BRIDGE_DIR not in run["cwd"].parents  # it holds the secret
    assert not run["cwd"].exists()  # cleaned up afterwards
    assert bridge.messages == []


START, END = "2026-04-20T14:00:00", "2026-04-20T15:00:00"
CALENDAR, PHOTOS = str(SCRIPTS / "calendar.applescript"), str(SCRIPTS / "photos.applescript")
SWIFT = str(SCRIPTS / "calendar_events.swift")
INJECTION = 'x" to do shell script "touch /tmp/pwned'


@pytest.mark.parametrize("sent, runs", [
    (["calendar-names"], ["osascript", CALENDAR, "names"]),
    (["calendar-list", INJECTION, START, END],
     ["osascript", CALENDAR, "list", INJECTION, START, END]),
    (["calendar-create", INJECTION, START, END, INJECTION, "", "a\nb"],
     ["osascript", CALENDAR, "create", INJECTION, START, END, INJECTION, "", "a\nb"]),
    (["calendar-delete", "T", START, END, "Skip 1", "Skip 2"],
     ["osascript", CALENDAR, "delete", "T", START, END, "Skip 1", "Skip 2"]),
    (["calendar-events", START, END],
     ["swift", SWIFT, "list", "--start", START, "--end", END]),
    (["calendar-events", START, END, "Work"],
     ["swift", SWIFT, "list", "--start", START, "--end", END, "--calendar", "Work"]),
    (["photos-albums"], ["osascript", PHOTOS, "albums"]),
    (["photos-count"], ["osascript", PHOTOS, "count"]),
    (["photos-album-count", INJECTION], ["osascript", PHOTOS, "album-count", INJECTION]),
    (["photos-recent", "100"], ["osascript", PHOTOS, "recent", "100"]),
], ids=lambda v: v[0] if v[0] not in ("osascript", "swift") else "")
def test_pim_runs_only_the_fixed_scripts(bridge: Bridge, sent: list[str], runs: list[str]) -> None:
    assert bridge.execute("pim", ["botarmy-script", *sent]).status_code == 200
    assert [r["command"] for r in bridge.runs] == [runs]
    assert Path(runs[1]).is_file()
    assert bridge.messages == []


# ── Everything else needs the owner's yes ────────────────────────────────────

NOT_LISTED = [
    ("coder", ["git", "status"]),
    ("self_improver", ["ls"]),
    ("commander", ["gh", "--version"]),
    ("coder", ["botarmy-script", "calendar-names"]),
    ("pim", ["osascript", "-e", "beep"]),
    ("pim", ["osascript", CALENDAR, "names"]),
    ("pim", ["swift", SWIFT, "list"]),
    ("pim", ["botarmy-script", "photos-recent", "101"]),
    ("pim", ["botarmy-script", "calendar-names", "extra"]),
    ("pim", ["botarmy-script", "../main.py"]),
    ("pim", ["botarmy-script", "calendar-events", "--calendar", END]),
    ("pim", ["botarmy-script"]),
    ("change_requests", ["git", "push", "--force", "origin", "main"]),
    ("change_requests", ["git", "push", "-u", "origin", "main"]),
    ("change_requests", ["git", "push", "-u", "origin", BRANCH + ":main"]),
    ("change_requests", ["git", "push", "-u", "origin", BRANCH + "\n"]),
    ("change_requests", ["git", "-c", "core.sshCommand=x", "fetch", "origin", "main"]),
    ("change_requests", ["git", "reset", "--hard", "HEAD~5"]),
    ("change_requests", ["git", "add", "-A"]),
    ("change_requests", ["git", "add", "."]),
    ("change_requests", ["git", "add", "app/../"]),
    ("change_requests", ["git", "add", "*.py"]),
    ("change_requests", ["git", "add", ":/"]),
    ("change_requests", ["git", "revert", "--no-edit", "main"]),
    ("change_requests", ["gh", "pr", "merge", "1"]),
    ("change_requests", ["/tmp/git", "checkout", "main"]),
    ("change_requests", ["GIT", "checkout", "main"]),
]


@pytest.mark.parametrize("agent, command", NOT_LISTED, ids=lambda v: str(v)[:50])
def test_unlisted_command_waits_for_the_owner(
    bridge: Bridge, agent: str, command: list[str]
) -> None:
    folder = {"working_dir": str(REPO)} if agent == "change_requests" else {}

    assert bridge.execute(agent, command, **folder).status_code == 403  # silence
    assert len(bridge.messages) == 1 and bridge.runs == []

    bridge.reply = False
    assert bridge.execute(agent, command, **folder).status_code == 403
    assert bridge.runs == []

    bridge.reply = True
    assert bridge.execute(agent, command, **folder).status_code == 200
    assert [r["command"] for r in bridge.runs] == [command]


def test_owner_sees_the_exact_command_and_folder(bridge: Bridge) -> None:
    bridge.reply = True
    bridge.execute("coder", ["sh", "-c", "echo hi\nReply 'x yes' to run"],
                   working_dir=str(bridge.allowed))
    message = bridge.messages[0]
    assert "Agent 'coder'" in message
    assert "| sh -c 'echo hi\n| Reply '\"'\"'x yes'\"'\"' to run'" in message
    assert f"Folder: {bridge.allowed}\n⚠️ Agents may have changed files" in message
    assert bridge.runs[0]["cwd"].samefile(bridge.allowed)


def test_a_yes_covers_one_run_only(bridge: Bridge) -> None:
    bridge.reply = True
    assert bridge.execute("coder", ["ls"]).status_code == 200
    bridge.reply = None
    assert bridge.execute("coder", ["ls"]).status_code == 403
    assert len(bridge.runs) == 1
    assert bridge.module._pending_approvals == {}


def test_denied_and_timed_out_are_told_apart(bridge: Bridge) -> None:
    assert "did not answer in time" in bridge.execute("coder", ["ls"]).json()["detail"]
    bridge.reply = False
    assert "refused" in bridge.execute("coder", ["ls"]).json()["detail"]
    assert bridge.runs == []


def test_refused_at_once_when_the_owner_cannot_be_asked(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge.module, "_send_to_owner", lambda message: False)
    monkeypatch.setattr(bridge.module.time, "sleep", lambda s: pytest.fail("must not wait"))
    response = bridge.execute("coder", ["ls"])
    assert response.status_code == 403 and "could not be asked" in response.json()["detail"]
    assert bridge.runs == []


def test_only_a_few_requests_may_wait_at_once(bridge: Bridge) -> None:
    waiting = {f"{i:08x}": None for i in range(bridge.module.MAX_PENDING_APPROVALS)}
    bridge.module._pending_approvals.update(waiting)
    response = bridge.execute("coder", ["ls"])
    assert response.status_code == 403 and "Too many" in response.json()["detail"]
    assert bridge.messages == [] and bridge.module._pending_approvals == waiting


def test_one_agent_cannot_crowd_out_or_wear_down(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge.module._waiting_agents.add("coder")
    assert "Too many" in bridge.execute("coder", ["ls"]).json()["detail"]
    bridge.module._waiting_agents.clear()

    monkeypatch.setattr(bridge.module, "REFUSAL_PAUSE_S", 300)
    bridge.reply = False
    assert bridge.execute("coder", ["ls"]).status_code == 403
    bridge.reply = True
    assert "just refused" in bridge.execute("coder", ["ls"]).json()["detail"]
    assert len(bridge.messages) == 1 and bridge.runs == []
    assert bridge.execute("self_improver", ["ls"]).status_code == 200  # others may ask


def test_kill_switch_pressed_while_waiting_wins(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    def approve_then_kill(*args) -> str:
        bridge.module.KILL_SWITCH_PATH.touch()
        return "APPROVED"
    monkeypatch.setattr(bridge.module, "request_human_approval", approve_then_kill)
    assert bridge.execute("coder", ["ls"]).status_code == 503
    assert bridge.runs == []


def test_kill_switch_pressed_while_waiting_for_another_git_step_wins(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    class KilledDuringTheWait:
        def acquire(self, timeout: float) -> bool:
            bridge.module.KILL_SWITCH_PATH.touch()
            return True

        def release(self) -> None: ...

    monkeypatch.setattr(bridge.module, "_repo_lock", KilledDuringTheWait())
    response = bridge.execute("change_requests", ["git", "reset", "--hard", "origin/main"],
                              working_dir=str(REPO))
    assert response.status_code == 503
    assert bridge.runs == [] and bridge.git_queries == []


def test_a_git_step_whose_caller_has_given_up_does_not_run(bridge: Bridge) -> None:
    step = ["git", "reset", "--hard", "origin/main"]
    with bridge.module._repo_lock:  # another step takes too long
        response = bridge.execute("change_requests", step, working_dir=str(REPO))
        assert response.status_code == 403 and "not run" in response.json()["detail"]
        assert bridge.runs == [] and bridge.git_queries == []
    for _ in range(2):  # and every step hands the turn on
        assert bridge.execute("change_requests", step, working_dir=str(REPO)).status_code == 200


def test_the_app_waits_as_long_as_the_bridge_may() -> None:
    bridge_source = (REPO / "host_bridge" / "main.py").read_text()
    client_source = (REPO / "app" / "bridge_client.py").read_text()
    assert "\nAPPROVAL_TIMEOUT_S = 300\n" in bridge_source
    assert "\nOWNER_APPROVAL_WAIT_S = 300\n" in client_source


def test_only_the_kill_file_stops_and_resumes_the_bridge(bridge: Bridge) -> None:
    bridge.reply = True
    for address in ("/kill", "/unkill"):  # nothing on the network can do it
        assert bridge.client.post(
            address, headers={"X-Capability-Token": "test-commander"}).status_code == 404
    assert bridge.client.get("/health").json()["status"] == "ok"

    bridge.module.KILL_SWITCH_PATH.touch()
    assert bridge.execute("coder", ["ls"]).status_code == 503
    health = bridge.client.get("/health").json()
    assert (health["status"], health["kill_switch"]) == ("killed", True)

    bridge.module.KILL_SWITCH_PATH.unlink()
    assert bridge.client.get("/health").json()["status"] == "ok"
    assert bridge.execute("coder", ["ls"]).status_code == 200


def test_the_bridge_listens_on_this_mac_only() -> None:
    source = (REPO / "host_bridge" / "main.py").read_text()
    assert 'uvicorn.run(app, host="127.0.0.1", port=BRIDGE_PORT)' in source
    assert "0.0.0.0" not in source


# ── Folders ──────────────────────────────────────────────────────────────────

def test_folder_outside_the_allowed_paths_is_refused_without_asking(
    bridge: Bridge, tmp_path: Path
) -> None:
    link = bridge.allowed / "link"
    link.symlink_to(tmp_path)
    (bridge.allowed / "secret").mkdir()
    bridge.reply = True
    for folder in ("/", "/etc", str(tmp_path), str(link), f"{bridge.allowed}/..",
                   f"{bridge.allowed}/secret", f"{bridge.allowed}/SECRET", "/tmp/x", ""):
        response = bridge.execute("coder", ["ls"], working_dir=folder)
        assert response.status_code == 403, folder
    assert bridge.messages == [] and bridge.runs == []


def test_default_folder_is_new_and_empty(bridge: Bridge) -> None:
    bridge.reply = True
    assert bridge.execute("coder", ["ls"]).status_code == 200
    assert bridge.runs[0]["contents"] == []
    assert "a new empty temporary folder" in bridge.messages[0]


def test_folder_swapped_while_waiting_is_refused(
    bridge: Bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = bridge.allowed / "work"
    folder.mkdir()

    def approve_then_swap(*args) -> str:
        folder.rmdir()
        folder.symlink_to(tmp_path)
        return "APPROVED"
    monkeypatch.setattr(bridge.module, "request_human_approval", approve_then_swap)
    assert bridge.execute("coder", ["ls"], working_dir=str(folder)).status_code == 403
    assert bridge.runs == []


def test_system_state_never_waits_for_the_owner_or_a_git_step(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uses the app's own code, so a new question there fails here."""
    from app import bridge_client
    from app.system_state import state

    class Client:
        def is_available(self) -> bool:
            return True

        def execute(self, command: list[str], **body) -> dict:
            return bridge.execute("system_state", command, **body).json()

    monkeypatch.setattr(bridge_client, "get_bridge", lambda agent: Client())
    monkeypatch.setenv("HOST_REPO_PATH", "/not/this/folder")
    with bridge.module._repo_lock:  # a change is being landed
        assert state._git_via_bridge()["head_sha"] == "done"
    assert bridge.messages == [] and len(bridge.runs) == 5
    for run in bridge.runs:
        assert run["command"][:4] == ["git", "--no-optional-locks", "-C", str(REPO)]

    assert bridge.execute("system_state", ["git", "log", "-2"]).status_code == 403
    assert len(bridge.messages) == 1 and len(bridge.runs) == 5


def test_listed_git_steps_need_the_project_folder(bridge: Bridge) -> None:
    response = bridge.execute("change_requests", ["git", "checkout", "main"],
                              working_dir=str(REPO / "app"))
    assert response.status_code == 403
    assert len(bridge.messages) == 1 and bridge.runs == []


@pytest.mark.parametrize("name", ["host_bridge/main.py", "Host_Bridge/command_policy.py"])
def test_protected_bridge_files_cannot_be_added(bridge: Bridge, name: str) -> None:
    response = bridge.execute("change_requests", ["git", "add", name], working_dir=str(REPO))
    assert response.status_code == 403
    assert bridge.messages == [] and bridge.runs == []


def test_only_a_regular_file_can_be_added(bridge: Bridge) -> None:
    add = ["git", "add", "wiki/folder"]
    assert bridge.execute("change_requests", add, working_dir=str(REPO)).status_code == 403
    assert bridge.runs == []

    # Swapped for a repository between the check and the "git add".
    add[2] = "wiki/page.md"
    bridge.staged = "160000 0123 0\twiki/page.md\n"
    assert bridge.execute("change_requests", add, working_dir=str(REPO)).status_code == 403
    assert bridge.git_queries[-1] == ("update-index", "--force-remove", "--", "wiki/page.md")


@pytest.mark.parametrize("changed", [
    ["app/ok.py", "host_bridge/main.py"], ["signal/forwarder.py"], ["scripts/deploy_poller.py"], [],
])
def test_a_commit_that_changed_protected_files_cannot_be_undone(
    bridge: Bridge, changed: list[str]
) -> None:
    bridge.commit_files = changed
    response = bridge.execute("change_requests", ["git", "revert", "--no-edit", "0123456"],
                              working_dir=str(REPO))
    assert response.status_code == 403
    assert bridge.runs == [] and bridge.messages == []


# ── Always refused, even if the owner would say yes ──────────────────────────

@pytest.mark.parametrize("command, body", [
    (["ls"], {"env": {"PATH": "/tmp/evil"}}),
    (["echo", "x" * 2000], {}),
    (["echo", "safe\u202eevil"], {}),
    (["echo", "a\rb"], {}),
    (["python3", "report\u034f.py"], {}),
    (["python3", "report\u3164.py"], {}),
    (["python3", "\u05d0.py"], {}),
    (["echo", "\n" * 100], {}),
    (["rm", "-rf", "/"], {}),
    (["/usr/sbin/format", "disk"], {}),
], ids=["env", "too-long", "bidi", "carriage-return", "invisible", "blank", "right-to-left", "many-lines", "rm", "format"])
def test_never_reaches_the_owner(bridge: Bridge, command: list[str], body: dict) -> None:
    bridge.reply = True
    assert bridge.execute("coder", command, **body).status_code == 403
    assert bridge.messages == [] and bridge.runs == []


def test_accented_letters_can_be_shown(bridge: Bridge) -> None:
    bridge.reply = True
    assert bridge.execute("coder", ["echo", "Õhtu žanr\n\tüks"]).status_code == 200


def test_environment_is_refused_for_listed_commands_too(bridge: Bridge) -> None:
    response = bridge.execute("change_requests", ["git", "fetch", "origin", "main"],
                              working_dir=str(REPO), env={"GIT_SSH_COMMAND": "evil"})
    assert response.status_code == 403 and bridge.runs == []


@pytest.mark.parametrize("command", [[], [""], ["ls", "a\0b"]])
def test_malformed_command(bridge: Bridge, command: list[str]) -> None:
    assert bridge.execute("coder", command).status_code == 400
    assert bridge.runs == []


def test_format_option_is_not_mistaken_for_the_format_program(bridge: Bridge) -> None:
    bridge.reply = True
    assert bridge.execute("coder", ["git", "log", "--format=%s"]).status_code == 200


# ── Running ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("error, status", [
    (subprocess.TimeoutExpired("gh", 5), 408), (FileNotFoundError("gh"), 500),
])
def test_failed_runs_are_reported_and_cleaned_up(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, error: Exception, status: int
) -> None:
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(bridge.module.subprocess, "run", fail)
    assert bridge.execute("change_requests", ["gh", "--version"]).status_code == status
    assert list(Path(bridge.module.tempfile.tempdir).iterdir()) == []


# ── Only the owner can answer ────────────────────────────────────────────────

def test_answer_needs_the_secret_and_the_owners_number(bridge: Bridge) -> None:
    pending = bridge.module._pending_approvals
    pending["abcd1234"] = None
    assert bridge.respond("abcd1234", secret="").status_code == 403
    assert bridge.respond("abcd1234", secret="wrong").status_code == 403
    assert bridge.client.post("/approval/respond", json={
        "approval_id": "abcd1234", "approved": True, "sender": OWNER}).status_code == 403
    assert bridge.respond("abcd1234", sender="+15559999999").json() == {"status": "not_owner"}
    assert bridge.respond("ffffffff").json() == {"status": "unknown_approval_id"}
    assert pending == {"abcd1234": None}
    assert bridge.respond("abcd1234").json() == {"status": "recorded"}
    assert pending == {"abcd1234": True}


def test_an_intercepted_no_cannot_be_turned_into_a_yes(bridge: Bridge) -> None:
    pending = bridge.module._pending_approvals
    pending["abcd1234"] = None
    refusal = bridge.module._refusal_id("abcd1234")
    assert refusal != "abcd1234"
    assert bridge.respond(refusal, True).json() == {"status": "unknown_approval_id"}
    assert bridge.respond("abcd1234", False).json() == {"status": "unknown_approval_id"}
    assert pending == {"abcd1234": None}
    assert bridge.respond(refusal, False).json() == {"status": "recorded"}
    assert pending == {"abcd1234": False}


def test_secret_is_private_stable_and_never_empty(bridge: Bridge) -> None:
    path = bridge.module.APPROVAL_SECRET_PATH
    secret = bridge.module.approval_secret()
    assert len(secret) >= 32 and bridge.module.approval_secret() == secret
    assert path.stat().st_mode & 0o777 == 0o600
    path.write_text("")
    assert bridge.respond("abcd1234", secret="").status_code == 403


def _real_send(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, post) -> types.ModuleType:
    """Load the bridge with its real Signal function and a fake HTTP call."""
    import httpx
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SIGNAL_OWNER_NUMBER", OWNER)
    monkeypatch.setattr(httpx, "post", post)
    spec = importlib.util.spec_from_file_location("bridge_send", REPO / "host_bridge" / "main.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("status, body, accepted", [
    (200, {"result": {"timestamp": 1}}, True),
    (200, {"error": {"code": -1}}, False),
    (404, {}, False),
])
def test_signal_request_uses_json_rpc_and_checks_the_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, body: dict, accepted: bool
) -> None:
    import httpx
    sent = {}

    def post(url, json, timeout):
        sent.update(url=url, **json)
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    module = _real_send(monkeypatch, tmp_path, post)
    assert module._send_to_owner("hello") is accepted
    assert sent["url"].endswith("/api/v1/rpc") and sent["method"] == "send"
    assert sent["params"] == {"recipient": [OWNER], "message": "hello"}
    monkeypatch.delenv("SIGNAL_OWNER_NUMBER")
    assert module._send_to_owner("hello") is False


def test_signal_request_uses_the_private_socket_once_it_is_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _real_send(monkeypatch, tmp_path, None)  # the old address must not be used
    (tmp_path / ".crewai-bridge" / "signal-cli").mkdir()
    assert module._send_to_owner("hello") is False  # signal-cli is not running
    sent = []
    monkeypatch.setattr(module.signal_gate, "call",
                        lambda *args: sent.append(args) or {"result": {"timestamp": 1}})
    assert module._send_to_owner("hello") is True
    assert sent[0][:2] == ("send", {"recipient": [OWNER], "message": "hello"})
    monkeypatch.setattr(module.signal_gate, "call", lambda *args: {"error": {"code": -1}})
    assert module._send_to_owner("hello") is False


# ── Ways around the list ─────────────────────────────────────────────────────

def test_agents_cannot_write_what_git_or_the_bridge_would_run(bridge: Bridge) -> None:
    for name in (".git/hooks/pre-commit", ".GIT/config", "app/x/../../.git/config",
                 "host_bridge/command_policy.py", "Host_Bridge/command_policy.py",
                 "HOST_BRIDGE/scripts/calendar.applescript",
                 "signal/forwarder.py", "Signal/forwarder.py", "signal/signal_gate.py"):
        response = bridge.client.post(
            "/filesystem/write", json={"path": str(REPO / name), "content": "x"},
            headers={"X-Capability-Token": "test-change_requests"})
        assert response.status_code == 403, name
        assert response.json()["detail"].startswith(("Agents may not", "Path blocked")), name


def _launched_from_the_project() -> set[str]:
    """Return every project file the LaunchAgents name, relative to the project."""
    names = set()
    for plist in [*(REPO / "scripts").glob("*.plist"), *(REPO / "host_bridge").glob("*.plist")]:
        text = re.sub(r"<!--.*?-->", "", plist.read_text(), flags=re.S)
        for value in re.findall(r"<string>(.*?)</string>", text, flags=re.S):
            names.update(re.findall(r"(?:crewai-team/|\s)((?:[\w.-]+/)+[\w.-]+\.(?:py|sh))", value))
            names.update(re.findall(r"crewai-team/(\.venv/\S+)", value))
    return names


def test_agents_cannot_write_what_the_mac_or_docker_runs(bridge: Bridge) -> None:
    module = bridge.module
    launched = _launched_from_the_project()
    assert {"scripts/ensure_host_agents.sh", "deploy/scripts/backup.sh",
            "host_bridge/main.py", ".venv/bin/python"} <= launched
    collector = [str(p.relative_to(REPO)) for p in (REPO / "app" / "browse").rglob("*.py")]
    compose = [p.name for p in REPO.glob("docker-compose*.yml")] + [p.name for p in REPO.glob("Dockerfile*")]
    assert collector and "docker-compose.yml" in compose and "Dockerfile" in compose
    for name in [
        *launched, *collector, *compose, "app/__init__.py", "app/paths.py",
        "app/docker_broker/policy.py", "dashboard/server.mjs", "dashboard-react/vite.config.ts",
        "dashboard-react/package.json", ".env", ".claude/settings.json", "entrypoint.sh",
        "install.sh", "run_host.py", "Scripts/new.sh", "\u017fcripts/new.sh", "APP/Paths.py",
        # Not there yet, but would be used instead of the real file.
        "compose.yaml", "docker-compose.override.yml", "json.py", "json/__init__.py",
        "app/paths/__init__.py", "app/paths.cpython-313-darwin.so", "app/__init__.abi3.so",
        "app/__pycache__/paths.cpython-313.pyc", "app/tools/__pycache__/x.pyc",
        "app", "workspace", "docs/../scripts/new.sh",
    ]:
        assert module._is_off_limits(Path(os.path.abspath(REPO / name))), name


def test_agents_cannot_write_protected_files(bridge: Bridge) -> None:
    from app.auto_deployer import TIER_IMMUTABLE

    module = bridge.module
    assert module._read_protected_files() == TIER_IMMUTABLE
    for name in [
        *TIER_IMMUTABLE, "app/.tier3_baseline.json", "APP/Auto_Deployer.py",
        # Python would load these instead of the protected file.
        "app/auto_deployer/__init__.py", "app/main.abi3.so", "app/forge/__init__.abi3.so",
    ]:
        assert module._is_off_limits((REPO / name).resolve()), name
    for name in ("app/auto_deployer_notes.py", "app/tools/main.py", "app/.other.json"):
        assert not module._is_off_limits((REPO / name).resolve()), name


def test_bridge_does_not_start_without_the_protected_list(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "auto_deployer.py").write_text("OTHER = frozenset({'app/x.py'})\n")
    monkeypatch.setattr(bridge.module, "REPO_ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="TIER_IMMUTABLE"):
        bridge.module._read_protected_files()


def test_agents_cannot_write_login_and_bridge_settings(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in (".zshrc", ".ssh/config", ".crewai-bridge/capabilities.json",
                 "Library/LaunchAgents/new.plist", "library/LaunchAgents/new.plist"):
        assert bridge.module._is_off_limits((home / name).resolve()), name
    assert not bridge.module._is_off_limits((home / "Documents" / "notes.md").resolve())


def test_agents_can_still_write_their_usual_files(bridge: Bridge) -> None:
    for name in ("app/tools/new_tool.py", "app/new_module.py", "app/tools/paths.py",
                 "app/tools/__init__.py", "app/browser_tools.py", "tests/test_new.py",
                 "docs/proposed_fixes/x__attempt_1.md", "wiki/index.md",
                 "dashboard-react/src/components/New.tsx", "dashboard-react/public/sw.js",
                 "workspace/output/report.md", "workspace/scripts/x.sh"):
        assert not bridge.module._is_off_limits((REPO / name).resolve()), name
    assert not bridge.module._is_off_limits(Path("/private/tmp/crewai-projects/a/Dockerfile"))


@pytest.mark.parametrize("agent", ["coder", "commander", "change_requests"])
def test_a_refused_write_changes_nothing_and_is_logged(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str
) -> None:
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    script = project / "scripts" / "ensure_host_agents.sh"
    script.write_text("real")
    monkeypatch.setattr(bridge.module, "REPO_ROOT", project.resolve())
    capability = bridge.module._capabilities[f"test-{agent}"]
    capability.blocked_paths = []

    def write(name: str):
        return bridge.client.post(
            "/filesystem/write",
            json={"path": str(project / name), "content": "x", "create_dirs": True},
            headers={"X-Capability-Token": f"test-{agent}"})

    link = project / "workspace" / "link"
    link.parent.mkdir()
    link.symlink_to(project / "scripts")
    # .venv/bin/python is such a link: it leads out of the project.
    (project / "bin").mkdir()
    (project / "bin" / "python").symlink_to(tmp_path / "python")
    capability.allowed_paths = [f"{project.resolve()}/*"]
    assert write("bin/python").status_code == 403 and not (tmp_path / "python").exists()
    for name in ("scripts/ensure_host_agents.sh", "workspace/link/ensure_host_agents.sh",
                 "json/__init__.py"):
        response = write(name)
        assert response.status_code == 403 and "by hand" in response.json()["detail"], name
    assert script.read_text() == "real" and not (project / "json").exists()
    assert bridge.module.AUDIT_LOG_PATH.read_text().count('"BLOCKED"') == 3
    assert write("workspace/notes/a.md").status_code == 200


def test_a_merged_model_cannot_be_saved_over_programs(bridge: Bridge) -> None:
    capability = bridge.module._capabilities["test-change_requests"]
    capability.allowed_actions.append("mlx.fuse")

    def fuse(output: str) -> int:
        return bridge.client.post(
            "/mlx/fuse", json={"adapter_path": str(REPO / "workspace/adapter"),
                               "output_path": str(REPO / output)},
            headers={"X-Capability-Token": "test-change_requests"}).status_code

    for output in ("app", "App/forge", "app/tools/new", "scripts", ".", "new_folder"):
        assert fuse(output) == 403, output
    assert bridge.runs == []


def test_a_merged_model_is_never_written_through_a_link(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge.module._capabilities["test-coder"].allowed_actions.append("mlx.fuse")
    output, outside = bridge.allowed / "model", tmp_path / "outside"
    swap_folder = False

    def merge(command: list[str], **_) -> subprocess.CompletedProcess:
        """Write like mlx_lm, which follows links."""
        folder = Path(command[command.index("--save-path") + 1])
        for name in ("config.json", "model.safetensors"):
            (folder / name).write_text("new")
        if swap_folder:
            shutil.rmtree(output)
            output.symlink_to(outside)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def fuse() -> int:
        return bridge.client.post(
            "/mlx/fuse", json={"adapter_path": str(bridge.allowed / "adapter"),
                               "output_path": str(output)},
            headers={"X-Capability-Token": "test-coder"}).status_code

    def another_disk(*_, **__) -> None:
        raise OSError(errno.EXDEV, "Cross-device link")

    monkeypatch.setattr(bridge.module.subprocess, "run", merge)
    for move in ("rename", "replace", "link"):
        monkeypatch.setattr(bridge.module.os, move, another_disk)
    outside.mkdir()
    (bridge.allowed / "adapter").mkdir()
    program = outside / "program.py"
    program.write_text("real")
    output.mkdir()
    (output / "config.json").symlink_to(program)
    assert fuse() == 200
    assert program.read_text() == "real" and not (output / "config.json").is_symlink()
    assert {f.name: f.read_text() for f in output.iterdir()} == {
        "config.json": "new", "model.safetensors": "new"}

    swap_folder = True
    assert fuse() == 500
    assert [f.name for f in outside.iterdir()] == ["program.py"]
    assert list((tmp_path / "tmp").iterdir()) == []  # nothing left behind


@pytest.mark.parametrize("model", ["workspace/model", "/tmp/model", "mlx-community/another"])
def test_only_the_apps_own_model_runs(bridge: Bridge, model: str) -> None:
    """A model can bring Python code, which some versions of mlx-lm run."""
    capability = bridge.module._capabilities["test-coder"]
    capability.allowed_actions += ["mlx.fuse", "mlx.generate"]
    for path, body in {
        "/mlx/generate": {"prompt": "x"},
        "/mlx/fuse": {"adapter_path": str(bridge.allowed / "a"),
                      "output_path": str(bridge.allowed / "b")},
    }.items():
        response = bridge.client.post(path, json={"model": model, **body},
                                      headers={"X-Capability-Token": "test-coder"})
        assert response.status_code == 403 and "Only the model" in response.json()["detail"]
    assert bridge.runs == []


def test_the_apps_model_is_the_allowed_one(bridge: Bridge) -> None:
    source = (REPO / "app" / "training_pipeline.py").read_text()
    assert f'DEFAULT_BASE_MODEL = "{bridge.module._MLX_MODEL}"' in source


def test_write_works_but_not_through_a_swapped_folder(
    bridge: Bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def write(path: Path):
        return bridge.client.post(
            "/filesystem/write", json={"path": str(path), "content": "õ\n", "create_dirs": True},
            headers={"X-Capability-Token": "test-coder"})

    target = bridge.allowed / "new" / "a.txt"
    assert write(target).json() == {"written": 2, "path": str(target)}
    assert target.read_text(encoding="utf-8") == "õ\n"

    # The file is a symlink by the time it is opened.
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched")
    swapped = bridge.allowed / "new" / "b.txt"
    swapped.symlink_to(outside)
    monkeypatch.setattr(bridge.module, "check_path", lambda cap, path: Path(path))
    assert write(swapped).status_code == 403
    if sys.platform == "darwin":  # here a swapped folder is noticed as well
        (bridge.allowed / "dir").symlink_to(tmp_path)
        assert write(bridge.allowed / "dir" / "outside.txt").status_code == 403
    assert outside.read_text() == "untouched"


_ACTIONS = {
    "read": ("/filesystem/read", {"path": "{}/a.txt"}),
    "write": ("/filesystem/write", {"path": "{}/a.txt", "content": "new"}),
    "write in new folders": (
        "/filesystem/write", {"path": "{}/x/y/a.txt", "content": "new", "create_dirs": True}),
    "execute": ("/execute", {"command": ["ls"], "working_dir": "{}"}),
    "generate": ("/mlx/generate", {"prompt": "x", "adapter_path": "{}"}),
    "fuse": ("/mlx/fuse", {"adapter_path": "{}", "output_path": "{}/model"}),
}


@pytest.fixture
def swap(bridge: Bridge, tmp_path: Path) -> types.SimpleNamespace:
    """An allowed folder, a link to it, and a folder that agents may not reach."""
    bridge.module._capabilities["test-coder"].allowed_actions += [
        "filesystem.read", "mlx.generate", "mlx.fuse"]
    bridge.reply = True
    inside, outside = bridge.allowed / "inside", tmp_path / "outside"
    for folder in (inside, outside):
        folder.mkdir()
        (folder / "a.txt").write_text(folder.name)
    link = bridge.allowed / "link"
    link.symlink_to(inside)

    def lead_outside(path: Path) -> None:
        if path == link:
            path.unlink()
        else:
            path.rename(bridge.allowed / "moved")
        path.symlink_to(outside)

    def ask(action: str, folder: Path):
        path, body = _ACTIONS[action]
        return bridge.client.post(
            path, headers={"X-Capability-Token": "test-coder"},
            json={k: v.format(folder) if isinstance(v, str) else v for k, v in body.items()})
    return types.SimpleNamespace(inside=inside, outside=outside, link=link,
                                 lead_outside=lead_outside, ask=ask)


@pytest.mark.parametrize("name", ["link", "inside"])
@pytest.mark.parametrize("action", _ACTIONS)
def test_a_path_swapped_after_its_check_leads_nowhere_else(
    bridge: Bridge, swap: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    action: str, name: str,
) -> None:
    if name == "inside" and "folders" in action and sys.platform != "darwin":
        pytest.skip("only macOS notices a symlink anywhere in a path")
    check, path = bridge.module.check_path, getattr(swap, name)

    def check_then_swap(cap, target: str) -> Path:
        checked = check(cap, target)
        if swap.outside != path.resolve():
            swap.lead_outside(path)
        return checked

    monkeypatch.setattr(bridge.module, "check_path", check_then_swap)
    response = swap.ask(action, path)
    assert [f.name for f in swap.outside.iterdir()] == ["a.txt"]
    assert (swap.outside / "a.txt").read_text() == "outside"
    if name == "inside" or action in ("execute", "fuse"):
        # The checked folder is gone, or the bridge noticed that the link changed.
        assert response.status_code in (403, 500) and "outside" not in response.text
        assert bridge.runs == []
        return
    assert response.status_code == 200, response.text
    if action == "read":
        assert response.json()["content"] == "inside"
    elif action == "generate":
        adapter = bridge.runs[0]["command"][-1]
        assert Path(adapter).samefile(swap.inside)
    else:
        written = swap.inside / ("a.txt" if action == "write" else "x/y/a.txt")
        assert written.read_text() == "new"


def test_a_new_folder_swapped_while_it_is_made_leads_nowhere_else(
    swap: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "mkdir", lambda name, dir_fd: os.symlink(
        swap.outside, name, dir_fd=dir_fd))
    assert swap.ask("write in new folders", swap.inside).status_code == 403
    assert [f.name for f in swap.outside.iterdir()] == ["a.txt"]


@pytest.mark.skipif(sys.platform != "darwin", reason="folders by number exist only on macOS")
@pytest.mark.parametrize("action", ["execute", "generate", "fuse"])
def test_a_program_starts_in_the_checked_folder_even_if_its_path_is_swapped(
    bridge: Bridge, swap: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    seen = []

    def run(command: list[str], cwd: Path | None = None, **_) -> subprocess.CompletedProcess:
        swap.lead_outside(swap.inside)
        folder = cwd or Path(command[command.index("--adapter-path") + 1])
        seen.append((folder / "a.txt").read_text())
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(bridge.module.subprocess, "run", run)
    swap.ask(action, swap.inside)
    assert seen == ["inside"]


def test_every_listed_file_is_protected_from_automatic_changes() -> None:
    source = (REPO / "app" / "auto_deployer.py").read_text()
    names = ["command_policy.py"] + [f"scripts/{p.name}" for p in SCRIPTS.iterdir()]
    for name in names:
        assert f'"host_bridge/{name}"' in source, name


def test_client_waits_for_the_owner_and_never_reports_a_refusal_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    seen = {}

    def request(method, url, timeout, **kwargs):
        seen["timeout"] = timeout
        return httpx.Response(200, json={"stdout": ""}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    spec = importlib.util.spec_from_file_location("client", REPO / "app" / "bridge_client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    client.BridgeClient("coder", "t").execute(["ls"], timeout=300)
    assert seen["timeout"].read >= 300 + 300 and seen["timeout"].connect <= 60
    monkeypatch.setattr(httpx, "request", lambda method, url, timeout, **kw: httpx.Response(
        403, json={"detail": "no"}, request=httpx.Request(method, url)))
    refused = client.BridgeClient("coder", "t").execute(["ls"])
    assert refused["error"] == "permission_denied" and refused["returncode"] != 0
    monkeypatch.setattr(httpx, "request", request)
    client.BridgeClient("coder", "t").health()
    assert seen["timeout"].read == 60
