"""The run-code tools, from the call to the output, without Docker.

The real Docker library talks to the real Docker filter. Behind it stands a fake
Docker that runs the container's command as a local process, so these tests
cover the request, the filter and the loader that unpacks the code.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("docker")

from app.docker_broker import server as broker_server  # noqa: E402
from app.forge.runtime import python_sandbox  # noqa: E402

CONTAINER = "c" * 64

class _FakeDocker(BaseHTTPRequestHandler):
    created: dict = {}
    process: subprocess.Popen | None = None
    calls: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        call = self.path.split("?")[0].rsplit("/", 1)[-1]
        _FakeDocker.calls.append(f"{self.command} {call}")
        status, payload = 200, b"{}"
        if call == "version":
            payload = b'{"ApiVersion": "1.43"}'
        elif call == "create":
            _FakeDocker.created = json.loads(body)
            status, payload = 201, json.dumps({"Id": CONTAINER, "Warnings": []}).encode()
        elif call == "json":
            payload = json.dumps({"Id": CONTAINER, "Config": {"Tty": False}}).encode()
        elif call == "start":
            command = list(_FakeDocker.created["Cmd"])
            assert command[:2] == ["python3", "-c"]
            command = [sys.executable if part == "python3" else part for part in command]
            environment = dict(entry.split("=", 1) for entry in _FakeDocker.created["Env"])
            _FakeDocker.process = subprocess.Popen(
                command, env={"PATH": os.environ["PATH"], **environment},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        elif call == "wait":
            payload = json.dumps({"StatusCode": _FakeDocker.process.wait()}).encode()
        elif call == "logs":
            output = _FakeDocker.process.stdout.read()
            payload = b"\x01\0\0\0" + len(output).to_bytes(4, "big") + output
        elif self.command == "DELETE" or call == "kill":
            _FakeDocker.process.kill()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = _answer


@pytest.fixture(autouse=True)
def docker_behind_the_filter(monkeypatch, tmp_path) -> Iterator[None]:
    _FakeDocker.calls = []
    # Only Linux has /dev/shm.
    monkeypatch.setattr(python_sandbox, "_CODE_FILE", str(tmp_path / "code"))
    monkeypatch.setenv("DOCKER_BROKER_OWNER", "crewai-team")
    monkeypatch.setattr(broker_server, "_own_containers", set())
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), handler)
               for handler in (_FakeDocker, broker_server._Handler)]
    for server in servers:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", f"http://127.0.0.1:{servers[0].server_port}")
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{servers[1].server_port}")
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    monkeypatch.setattr(python_sandbox, "get_settings", lambda: SimpleNamespace(
        sandbox_image="crewai-sandbox:latest", sandbox_timeout_seconds=20,
        sandbox_memory_limit="512m", sandbox_cpu_limit=0.5))
    yield
    for server in servers:
        server.shutdown()
        server.server_close()


def _forge(source: str, params: dict | None = None, **options: int) -> dict:
    return python_sandbox.run_python_sandbox(None, source, params or {}, **options)


def test_a_forged_tool_gets_its_parameters_and_returns_its_result():
    outcome = _forge("def run(name, n):\n    return {'hello': name * n}", {"name": "õ'\"{}", "n": 2})
    assert outcome["ok"], outcome["error"]
    assert outcome["result"] == {"hello": "õ'\"{}õ'\"{}"}
    host = _FakeDocker.created["HostConfig"]
    assert host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"]
    assert _FakeDocker.created["NetworkDisabled"] and "Binds" not in host
    assert _FakeDocker.calls[-1].startswith("DELETE")


def test_a_failing_forged_tool_reports_its_own_error():
    outcome = _forge("def run():\n    raise ValueError('no such town')")
    assert not outcome["ok"]
    assert outcome["error"] == "ValueError: no such town"


def test_output_from_before_a_failed_exit_is_not_a_result():
    outcome = _forge("import sys\ndef run():\n    print('{\"progress\": 1}')\n    sys.exit(3)")
    assert not outcome["ok"]
    assert "exit code 3" in outcome["error"] and "progress" in outcome["error"]


def test_large_parameters_fit():
    # About 540 KB once encoded; macOS allows 1 MB ("sysctl kern.argmax").
    outcome = _forge("def run(text):\n    return len(text)", {"text": "x" * 400_000})
    assert outcome["result"] == 400_000, outcome["error"]


def test_a_forged_tool_is_stopped_at_the_time_limit():
    outcome = _forge("import time\ndef run():\n    time.sleep(60)", timeout_seconds=1)
    assert not outcome["ok"] and "exceeded 1s" in outcome["error"]
    assert _FakeDocker.calls[-1].startswith("DELETE")
    assert _FakeDocker.process.wait(timeout=5) != 0


@pytest.mark.parametrize("interpreter,code,expected", [
    (["bash"], "basename \"$0\"; env | grep -c SANDBOX_CODE", b"code\n0\n"),
    (["node", "--max-old-space-size=256"],
     "console.log(require.main === module, require('fs').realpathSync(__filename) === __filename)",
     b"true true\n"),
    (["ruby"], "puts __FILE__ == $0, File.realpath(__FILE__) == File.expand_path(__FILE__)",
     b"true\ntrue\n"),
    ([sys.executable], "import os\nprint(any('SANDBOX' in n for n in os.environ), 'õ')", "False õ\n".encode()),
    ([sys.executable], "", b""),
])
def test_the_loader_starts_the_interpreter_on_the_code(interpreter, code, expected):
    if shutil.which(interpreter[0]) is None:
        pytest.skip(f"no {interpreter[0]} here")
    command, environment = python_sandbox.pack_code(interpreter, code)
    done = subprocess.run([sys.executable, *command[1:]],
                          env={"PATH": os.environ["PATH"], "PYTHONUTF8": "1", **environment},
                          capture_output=True, timeout=20)
    assert done.stdout == expected, done.stderr


def test_the_code_goes_to_the_one_writable_folder():
    """Docker keeps /dev/shm writable in a read-only container, and nothing else."""
    source = Path(python_sandbox.__file__).read_text()
    assert '_CODE_FILE = "/dev/shm/code"' in source


def test_every_part_of_the_code_fits_in_one_variable():
    _, environment = python_sandbox.pack_code(["python3"], "x" * 512_000)
    assert all(len(name) + len(part) + 2 <= 128 * 1024 for name, part in environment.items())
    assert list(environment) == sorted(environment)


def test_execute_code_runs_through_the_filter(monkeypatch):
    pytest.importorskip("crewai")
    # The app's settings require these, and a clean checkout has no .env.
    for name in ("ANTHROPIC_API_KEY", "BRAVE_API_KEY", "GATEWAY_SECRET"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("SIGNAL_BOT_NUMBER", "+10000000000")
    monkeypatch.setenv("SIGNAL_OWNER_NUMBER", "+10000000001")
    from app.tools import code_executor
    run = getattr(code_executor.execute_code, "func", code_executor.execute_code)
    assert run("Python", "print(6 * 7)") == "42\n"
    assert run("bash", "echo hi; exit 3") == "hi\n"
    assert "Binds" not in _FakeDocker.created["HostConfig"]
