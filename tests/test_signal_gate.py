"""signal/signal_gate.py: what containers may ask signal-cli, over a real socket.

A small stand-in for signal-cli listens on the private socket and records the
requests that reach it. The gate runs on a free port.
"""
from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO = Path(__file__).resolve().parent.parent
OWNER, BOT, SECRET = "+100", "+200", "test-secret"


def _load(path: str):
    name = Path(path).stem + "_under_test"
    spec = importlib.util.spec_from_file_location(name, REPO / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _SignalCli:
    """Answers like signal-cli: one JSON line per request, with the same id."""

    def __init__(self, folder: Path) -> None:
        self.requests: list[dict] = []
        self.reply: dict = {"result": {"timestamp": 42}}
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                for line in self.rfile:
                    request = json.loads(line)
                    outer.requests.append(request)
                    note = {"jsonrpc": "2.0", "method": "receive", "params": {}}
                    for answer in (note, {"id": request["id"], **outer.reply}):
                        self.wfile.write(json.dumps(answer).encode() + b"\n")

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(folder / "socket"), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gate():
    return _load("signal/signal_gate.py")


@pytest.fixture
def signal_cli(gate, monkeypatch):
    # A short path: macOS allows about 100 characters for a socket's name.
    folder = Path(tempfile.mkdtemp(prefix="sg", dir="/tmp"))
    monkeypatch.setattr(gate, "SOCKET_FOLDER", folder)
    monkeypatch.setenv("SIGNAL_OWNER_NUMBER", OWNER)
    monkeypatch.setenv("GATEWAY_SECRET", SECRET)
    stand_in = _SignalCli(folder)
    yield stand_in
    stand_in.stop()
    shutil.rmtree(folder)


@pytest.fixture
def ask(gate, signal_cli):
    """Send a request to the gate as a container would; return (status, answer)."""
    server = gate._GateServer(("127.0.0.1", 0), gate._Gate)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def _ask(method=None, params=None, *, secret=SECRET, body=None, path="/api/v1/rpc"):
        body = body if body is not None else json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        headers = {} if secret is None else {"Authorization": f"Bearer {secret}"}
        line = http.client.HTTPConnection(*server.server_address, timeout=10)
        line.request("POST", path, body, headers)
        answer = line.getresponse()
        return answer.status, json.loads(answer.read())

    yield _ask
    server.shutdown()
    server.server_close()


@pytest.fixture
def workspace(gate, tmp_path, monkeypatch):
    folder = tmp_path / "workspace"
    (folder / "output").mkdir(parents=True)
    monkeypatch.setattr(gate, "WORKSPACE", folder)
    return folder


def _message(text="hello", **more):
    return {"recipient": [OWNER], "message": text, **more}


# ── What the app needs ───────────────────────────────────────────────────────

def test_a_message_reaches_signal_cli_and_the_timestamp_comes_back(ask, signal_cli):
    status, answer = ask("send", _message("Tere 👋\nline two"))
    assert (status, answer["result"]) == (200, {"timestamp": 42})
    assert signal_cli.requests == [{
        "jsonrpc": "2.0", "id": 1, "method": "send", "params": _message("Tere 👋\nline two")}]


def test_a_reaction_and_the_version_reach_signal_cli(ask, signal_cli):
    reaction = {"recipient": [OWNER], "emoji": "👀", "target-author": OWNER, "target-timestamp": 7}
    assert ask("sendReaction", reaction)[0] == 200
    assert ask("version")[0] == 200
    assert [r["params"] for r in signal_cli.requests] == [reaction, {}]


def test_an_error_of_signal_cli_is_passed_back(ask, signal_cli):
    signal_cli.reply = {"error": {"message": "rate limited"}}
    status, answer = ask("send", _message())
    assert status == 200 and answer["error"]["message"] == "rate limited"
    assert "result" not in answer


def test_a_stopped_signal_cli_gives_an_error_answer(ask, signal_cli, gate):
    (gate.SOCKET_FOLDER / "socket").unlink()
    status, answer = ask("version")
    assert status == 502 and "error" in answer


def test_an_attachment_is_sent_as_its_contents_even_without_text(ask, signal_cli, workspace):
    file = workspace / "output" / "Raport; õ,1.pdf"
    file.write_bytes(b"%PDF content")
    assert ask("send", _message("", attachments=[str(file)]))[0] == 200
    head, data = signal_cli.requests[0]["params"]["attachments"][0].split(",")
    assert base64.b64decode(data) == b"%PDF content"
    kind, name, encoding = head.split(";")
    assert (kind, encoding) == ("data:application/pdf", "base64")
    assert unquote(name) == "filename=Raport; õ,1.pdf"


# ── What containers must not do ──────────────────────────────────────────────

@pytest.mark.parametrize("secret", [None, "", "wrong", "test-secret ", "tëst"])
def test_without_the_gateway_secret_nothing_works(ask, signal_cli, secret):
    if secret == "tëst":
        secret = "tëst".encode("utf-8").decode("latin-1")
    # http.client strips nothing, but servers trim a value's outer spaces.
    status = ask("version", secret="test-secretx" if secret == "test-secret " else secret)[0]
    assert status == 401 and signal_cli.requests == []


def test_an_unset_secret_lets_nobody_in(ask, signal_cli, monkeypatch):
    monkeypatch.delenv("GATEWAY_SECRET")
    assert ask("version", secret="")[0] == 401
    assert signal_cli.requests == []


@pytest.mark.parametrize("method", [
    "receive", "subscribeReceive", "listAccounts", "updateProfile", "link", "remoteDelete",
    "sendSyncRequest", "addDevice", "getAttachment", "Send", "", None, ["send"], {"a": 1},
])
def test_other_calls_are_refused(ask, signal_cli, method):
    assert ask(method, _message())[0] == 403
    assert signal_cli.requests == []


@pytest.mark.parametrize("params", [
    {"recipient": [BOT], "message": "x"},
    {"recipient": [OWNER, BOT], "message": "x"},
    {"recipient": OWNER, "message": "x"},
    {"message": "x"},
    _message(groupId="abc"),
    _message(noteToSelf=True),
    _message(editTimestamp=1),
    _message(**{"edit-timestamp": 1}),
    _message(quoteMessage="x"),
    _message(account=BOT),
    {"recipient": [OWNER]},
    {"recipient": [OWNER], "message": ["x"]},
    None, [], "x",
])
def test_other_recipients_and_parameters_are_refused(ask, signal_cli, params):
    assert ask("send", params)[0] == 403
    assert signal_cli.requests == []


def test_no_owner_means_no_message(ask, signal_cli, monkeypatch):
    monkeypatch.setenv("SIGNAL_OWNER_NUMBER", "")
    assert ask("send", {"recipient": [""], "message": "x"})[0] == 403


@pytest.mark.parametrize("text", [
    "🔐 COMMAND APPROVAL\nAgent 'coder' wants to run this", "COMMAND \n APPROVAL",
    "1a2b3c4d yes", "Reply '1a2b3c4d yes' to run it once", "1A2B3C4D  YES",
    "1a2b3c4d\u200b yes", "１ａ２ｂ３ｃ４ｄ yes", "1a2b\u200b3c4d yes",
    "COMMAND\ufe0f APPROVAL",
])
def test_a_text_like_a_command_approval_is_refused(ask, signal_cli, text):
    assert ask("send", _message(text))[0] == 403
    assert signal_cli.requests == []


@pytest.mark.parametrize("text", [
    "approve 73483ad2", "Commit 1a2b3c4d is live", "The command needs approval on Signal", "yes",
    "Commit deadbeef.\n\nYes, it is deployed.", "Order 20261225 - yes, confirmed",
])
def test_ordinary_texts_pass(ask, text):
    assert ask("send", _message(text))[0] == 200


@pytest.mark.parametrize("body", [
    "", "no json", "[]", "[" * 50_000, json.dumps([{"method": "send", "params": _message()}]),
    '{"method": "send", "params": ' + json.dumps(_message()) + ', "method": "receive"}',
])
def test_malformed_requests_are_refused(ask, signal_cli, body):
    assert ask(body=body)[0] == 403
    assert signal_cli.requests == []


def test_other_addresses_and_huge_requests_are_refused(ask, signal_cli):
    assert ask("version", path="/api/v1/events")[0] == 403
    try:
        assert ask("send", _message("x" * 300_000))[0] == 403
    except ConnectionError:
        pass  # the gate hung up before it had all been sent
    assert signal_cli.requests == []


# ── Attachments ──────────────────────────────────────────────────────────────

def test_only_workspace_files_can_be_attached(ask, signal_cli, workspace):
    outside = workspace.parent / "approval_secret"
    outside.write_text("private")
    output = workspace / "output"
    (output / "link.txt").symlink_to(outside)
    (workspace / "linked").symlink_to(workspace.parent)
    os.mkfifo(output / "pipe")
    (output / "empty").touch()
    for path in [
        str(outside), f"{workspace}/../approval_secret", f"{output}/link.txt",
        f"{workspace}/linked/approval_secret", f"{output}/pipe", f"{output}/empty",
        str(output), str(workspace), f"{output}/missing", f"{output}/a\0b", "output/link.txt",
        "data:text/plain;base64,eA==", "", 5, None,
    ]:
        assert ask("send", _message(attachments=[path]))[0] == 403, path
    assert ask("send", _message(attachments=str(output)))[0] == 403
    assert signal_cli.requests == []


def test_attachments_have_one_shared_size_limit(ask, signal_cli, workspace, gate, monkeypatch):
    monkeypatch.setattr(gate, "_MAX_ATTACHMENTS_BYTES", 10)
    files = [workspace / name for name in ("a.txt", "b.txt")]
    for file in files:
        file.write_bytes(b"123456")
    assert ask("send", _message(attachments=[str(files[0])]))[0] == 200
    assert ask("send", _message(attachments=[str(file) for file in files]))[0] == 403


# ── Programs on the Mac ──────────────────────────────────────────────────────

def test_a_silent_signal_cli_is_a_timeout(gate, signal_cli):
    signal_cli.reply = {"id": 2}
    with pytest.raises(TimeoutError):
        gate.call("receive", {"timeout": 1}, timeout=0.2)


def test_without_the_folder_the_programs_use_the_old_address(gate, monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "SOCKET_FOLDER", tmp_path / "not-there")
    assert not gate.in_use()


def test_the_forwarders_image_has_what_it_loads():
    assert "COPY forwarder.py signal_gate.py /app/" in (REPO / "signal/Dockerfile").read_text()


def test_the_forwarder_reads_over_the_private_socket(signal_cli, gate, monkeypatch):
    forwarder = _load("signal/forwarder.py")
    monkeypatch.setattr(forwarder, "signal_gate", gate)
    monkeypatch.setattr(forwarder._signal_session, "post", None)  # must not be used
    signal_cli.reply = {"result": [{"envelope": {}}]}
    assert forwarder._receive_messages() == [{"envelope": {}}]
    assert signal_cli.requests[-1]["method"] == "receive"
    assert forwarder._check_signal_cli_alive()
    signal_cli.reply = {"id": 2}
    monkeypatch.setattr(gate, "call", lambda *a, _call=gate.call: _call(*a[:2], timeout=0.2))
    assert forwarder._receive_messages() is forwarder._STALL
    (gate.SOCKET_FOLDER / "socket").unlink()
    assert forwarder._receive_messages() is None
    assert not forwarder._check_signal_cli_alive()


@pytest.mark.parametrize("script", ["scripts/gateway_watchdog.py", "scripts/deploy_poller.py"])
def test_mac_alerts_use_the_private_socket(script, signal_cli, gate, monkeypatch):
    program = _load(script)
    monkeypatch.setattr(program, "signal_gate", gate)
    monkeypatch.setattr(program, "SIGNAL_OWNER", OWNER, raising=False)
    program.signal_alert("gateway restarted")
    assert signal_cli.requests[0]["params"] == _message("gateway restarted")


def test_the_keeper_script_can_send_an_alert(signal_cli, gate, tmp_path):
    """scripts/ensure_host_agents.sh runs signal_gate.py as a program."""
    folder = Path(tempfile.mkdtemp(prefix="sg", dir="/tmp"))
    try:
        (folder / ".crewai-bridge").mkdir()
        (folder / ".crewai-bridge" / "signal-cli").symlink_to(gate.SOCKET_FOLDER)
        subprocess.run(
            [sys.executable, str(REPO / "signal/signal_gate.py"), OWNER, "agents recovered"],
            env={**os.environ, "HOME": str(folder)}, check=True, timeout=20)
    finally:
        shutil.rmtree(folder)
    assert signal_cli.requests[0]["params"] == _message("agents recovered")
    assert 'signal/signal_gate.py" "$SIGNAL_OWNER"' in (
        REPO / "scripts/ensure_host_agents.sh").read_text()


def test_the_app_can_send_through_the_gate(gate, signal_cli, workspace, monkeypatch) -> None:
    """The app's own Signal client → the gate → signal-cli."""
    # The app's settings require these too, and a clean checkout has no .env.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("BRAVE_API_KEY", "test")
    monkeypatch.setenv("SIGNAL_BOT_NUMBER", BOT)
    client_module = pytest.importorskip("app.signal_client")
    server = gate._GateServer(("127.0.0.1", 0), gate._Gate)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    address = "http://127.0.0.1:%d" % server.server_address[1]
    monkeypatch.setattr(client_module, "get_gateway_secret", lambda: SECRET)
    file = workspace / "output" / "a.md"
    file.write_text("hello")
    client = client_module.SignalClient()
    try:
        assert client._send_http(address, OWNER, "Tere") == 42
        assert client._send_http(address, OWNER, "", [str(file)]) == 42
        assert client._react_http(address, OWNER, "👀", OWNER, 7) is True
        assert client._send_http(address, BOT, "Tere") is None
        monkeypatch.setattr(client_module, "get_gateway_secret", lambda: "wrong")
        assert client._send_http(address, OWNER, "Tere") is None
    finally:
        server.shutdown()
        server.server_close()
    assert [r["method"] for r in signal_cli.requests] == ["send", "send", "sendReaction"]


def test_idle_connections_cannot_use_up_the_forwarders_files(gate, signal_cli) -> None:
    server = gate._GateServer(("127.0.0.1", 0), gate._Gate)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    idle = [socket.create_connection(server.server_address, timeout=5) for _ in range(40)]
    try:
        # The gate hangs up on all but the first ones.
        for line in idle[gate._MAX_CONNECTIONS:]:
            assert line.recv(1) == b""
        idle[0].setblocking(False)
        with pytest.raises(BlockingIOError):
            idle[0].recv(1)
        for line in idle:
            line.close()
        # Their places are free again, however often this happens.
        deadline = time.monotonic() + 5
        while server._free._value < gate._MAX_CONNECTIONS and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server._free._value == gate._MAX_CONNECTIONS
    finally:
        for line in idle:
            line.close()
        server.shutdown()
        server.server_close()


def test_the_dashboard_check_sends_the_gateway_secret() -> None:
    dashboard = (REPO / "app/control_plane/dashboard_routes_ops_misc.py").read_text()
    assert 'f"Bearer {get_gateway_secret()}"' in dashboard
