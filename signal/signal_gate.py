"""The Mac's private line to signal-cli, and the gate in front of it.

IMMUTABLE: this file is in TIER_IMMUTABLE (app/auto_deployer.py).

signal-cli reads and writes Signal messages as the bot and has no login. So it
listens only on a socket file inside a folder that belongs to the Mac user
(~/.crewai-bridge/signal-cli), which containers cannot open. Programs on the
Mac use ``call``.

Containers reach only the gate, on the address signal-cli used to have
(127.0.0.1:7583). It asks for the gateway secret and passes on only what the
app needs: the version, and messages and reactions to the owner. Reading
messages is not among them, because the owner's answers to command approvals
arrive that way. signal/forwarder.py runs the gate.

As long as signal-cli has not been moved to the socket, its folder does not
exist, ``in_use`` is False, and the programs use the old address. See
docs/SIGNAL_RESILIENCE.md. Standard library only, for macOS's Python 3.9.
"""
from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import re
import socket
import stat
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

SOCKET_FOLDER = Path.home() / ".crewai-bridge" / "signal-cli"
GATE_ADDRESS = ("127.0.0.1", 7583)
WORKSPACE = Path(__file__).absolute().parent.parent / "workspace"

_MAX_REQUEST_BYTES = 256 * 1024
_MAX_ATTACHMENTS_BYTES = 25 * 1024 * 1024  # as in app/tools/signal_attachment.py
_SIGNAL_CLI_TIMEOUT_S = 30.0

_FIELDS = {
    "send": {"recipient", "message", "attachments"},
    "sendReaction": {"recipient", "emoji", "target-author", "target-timestamp"},
}

# The forwarder shares this process and its limit of open files.
_MAX_CONNECTIONS = 16

# Command approvals come from the host bridge, never from a container. This
# catches plain imitations of its message, not every disguise. An imitation
# approves nothing by itself: only the bridge's own ids count.
_LOOKS_LIKE_APPROVAL = re.compile(
    r"COMMAND\s+APPROVAL|\b[0-9a-fA-F]{8}[ \t'\"`‘’“”]+(?i:yes)\b")


class Refused(Exception):
    """The gate does not pass this request on."""


def _log(message: str) -> None:
    print(f"[signal-gate] {message}", flush=True)


# ── The private line ─────────────────────────────────────────────────────────

def in_use() -> bool:
    """True once signal-cli has been moved to the private socket."""
    return SOCKET_FOLDER.is_dir()


def call(method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    """Ask signal-cli and return its answer, with "result" or "error" in it.

    Raises socket.timeout if no answer comes in time, and another OSError if
    signal-cli is not running.
    """
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as line:
        line.settimeout(timeout)
        line.connect(str(SOCKET_FOLDER / "socket"))
        line.sendall(json.dumps(request).encode() + b"\n")
        with line.makefile("rb") as answers:
            for answer in answers:
                reply = json.loads(answer)
                if reply.get("id") == 1:
                    return reply
    raise ConnectionError("signal-cli closed the connection without an answer")


def send(recipient: str, message: str, timeout: float = 15.0) -> dict[str, Any]:
    """Send a text from a program on the Mac. Same answer and errors as ``call``."""
    return call("send", {"recipient": [recipient], "message": message}, timeout)


# ── What a container may ask ─────────────────────────────────────────────────

def _read_workspace_file(path: str, limit: int) -> bytes:
    """Read a file in the workspace without following any link in it.

    Containers can write there, so a link could point at any file of the Mac.
    """
    try:
        parts = Path(path).relative_to(WORKSPACE).parts
    except ValueError:
        raise Refused("attachments must be in the workspace folder") from None
    if not parts or ".." in parts:
        raise Refused("attachments must be in the workspace folder")
    opened = [os.open(WORKSPACE, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts[:-1]:
            opened.append(os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=opened[-1]))
        # O_NONBLOCK: a pipe in place of the file must not make us wait.
        opened.append(os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=opened[-1]))
        if not stat.S_ISREG(os.fstat(opened[-1]).st_mode):
            raise Refused("an attachment is not a file")
        with open(opened[-1], "rb", closefd=False) as file:
            content = file.read(limit + 1)
    except OSError as e:
        raise Refused(f"an attachment could not be read: {e.strerror}") from None
    finally:
        for descriptor in opened:
            os.close(descriptor)
    if not content or len(content) > limit:
        raise Refused("an attachment is empty, or the attachments are too large")
    return content


def _as_data_uris(paths: Any) -> list[str]:
    """Replace file paths by the files' contents, so signal-cli opens no file itself."""
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise Refused("attachments must be a list of paths")
    uris, room = [], _MAX_ATTACHMENTS_BYTES
    for path in paths:
        content = _read_workspace_file(path, room)
        room -= len(content)
        kind = mimetypes.guess_type(path)[0] or "application/octet-stream"
        name = quote(Path(path).name, safe="")
        uris.append(f"data:{kind};filename={name};base64,{base64.b64encode(content).decode()}")
    return uris


def _looks_like_approval(text: str) -> bool:
    normal = unicodedata.normalize("NFKC", text)
    visible = "".join(c for c in normal if unicodedata.category(c) not in ("Cf", "Mn"))
    return bool(_LOOKS_LIKE_APPROVAL.search(visible))


def check_request(method: Any, params: Any) -> dict[str, Any]:
    """Return the parameters to pass on to signal-cli, or raise Refused."""
    if method == "version":
        return {}
    if method not in ("send", "sendReaction"):
        raise Refused("this Signal call is not allowed")
    if not isinstance(params, dict) or not _FIELDS[method].issuperset(params):
        raise Refused("a parameter is not allowed")
    owner = os.environ.get("SIGNAL_OWNER_NUMBER", "").strip()
    if not owner or params.get("recipient") != [owner]:
        raise Refused("only the owner may be written to")

    if method == "sendReaction":
        emoji, author = params.get("emoji"), params.get("target-author")
        when = params.get("target-timestamp")
        if not (isinstance(emoji, str) and len(emoji) <= 16
                and isinstance(author, str) and isinstance(when, int)):
            raise Refused("the reaction is not complete")
        return {"recipient": [owner], "emoji": emoji,
                "target-author": author, "target-timestamp": when}

    message = params.get("message")
    if not isinstance(message, str):
        raise Refused("the message is not text")
    if _looks_like_approval(message):
        raise Refused("the message looks like a command approval")
    checked = {"recipient": [owner], "message": message}
    if params.get("attachments"):
        checked["attachments"] = _as_data_uris(params["attachments"])
    return checked


# ── The gate ─────────────────────────────────────────────────────────────────

class _Gate(BaseHTTPRequestHandler):
    timeout = 10  # seconds without data from the caller

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _answer(self, status: int, reply: dict[str, Any]) -> None:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, **reply}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _is_gateway(self) -> bool:
        secret = os.environ.get("GATEWAY_SECRET", "")
        given = self.headers.get("Authorization", "")
        return bool(secret) and hmac.compare_digest(
            given.encode("utf-8", "replace"), f"Bearer {secret}".encode())

    def do_POST(self) -> None:
        length = self.headers.get("Content-Length", "")
        small = re.fullmatch("[0-9]{1,6}", length) and int(length) <= _MAX_REQUEST_BYTES
        body = self.rfile.read(int(length)) if small else None
        if not self._is_gateway():
            _log("REFUSED a request without the gateway secret")
            return self._answer(401, {"error": {"message": "gateway secret missing or wrong"}})
        try:
            if self.path != "/api/v1/rpc" or body is None:
                raise Refused("wrong address, or the request is too large")
            request = json.loads(body)
            if not isinstance(request, dict):
                raise Refused("the request is not an object")
            params = check_request(request.get("method"), request.get("params"))
        except (Refused, ValueError, RecursionError) as e:
            _log(f"REFUSED a request: {e}")
            return self._answer(403, {"error": {"message": f"signal-gate refused: {e}"}})
        try:
            reply = call(request["method"], params, _SIGNAL_CLI_TIMEOUT_S)
        except (OSError, ValueError) as e:
            _log(f"no answer from signal-cli: {type(e).__name__}")
            return self._answer(502, {"error": {"message": "no answer from signal-cli"}})
        self._answer(200, {key: reply[key] for key in ("result", "error") if key in reply})


class _GateServer(ThreadingHTTPServer):
    """Hangs up on callers beyond _MAX_CONNECTIONS at a time."""

    def __init__(self, *args: Any) -> None:
        self._free = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:  # no thread was started, so nobody else frees it
            self._free.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._free.release()


def run_gate() -> None:
    """Run the gate for ever, from the moment signal-cli has left its old address."""
    while True:
        if in_use():
            try:
                server = _GateServer(GATE_ADDRESS, _Gate)
            except OSError as e:
                _log(f"address {GATE_ADDRESS} is not free yet: {e.strerror}")
            else:
                _log(f"listening on {GATE_ADDRESS}")
                for name in ("GATEWAY_SECRET", "SIGNAL_OWNER_NUMBER"):
                    if not os.environ.get(name):
                        _log(f"WARNING: {name} is not set, so every message will be refused")
                server.serve_forever()
        time.sleep(30)


if __name__ == "__main__":  # signal_gate.py <recipient> <message>, for shell scripts
    sys.exit("error" in send(sys.argv[1], sys.argv[2]))
