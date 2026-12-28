"""The Docker filter: the only way from the gateway to Docker.

IMMUTABLE: this file is in TIER_IMMUTABLE (app/auto_deployer.py).

Run as ``python -m app.docker_broker``. Listens on ``DOCKER_BROKER_LISTEN``
(default ``0.0.0.0:2375``) and talks to ``DOCKER_BROKER_UPSTREAM`` (default
``http://docker-proxy:2375``). It lets through only the calls the app makes:

- start a container that app/docker_broker/policy.py allows;
- follow, read, stop and remove a container the filter itself created;
- a few facts about Docker, cut down to the fields the app uses.

The filter writes every request to Docker itself. It never passes on the
caller's body, headers or unknown parameters. It has no Docker socket of its
own, so when it fails, Docker is out of reach rather than open.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from app.docker_broker.policy import (
    Refused,
    clean_create_body,
    image_allowlist,
    is_allowed_image,
    own_label,
)

logger = logging.getLogger("docker_broker")

# "wait" answers only when the container ends. The gateway's own time limit is
# the one that matters.
_WAIT_TIMEOUT = float(os.environ.get("DOCKER_BROKER_UPSTREAM_TIMEOUT", "1800"))
_QUICK_TIMEOUT = 60.0  # for every other call
_MAX_BODY_BYTES = 8 * 1024 * 1024
_RETRY_SECONDS = 2.0
# Every running job holds one connection, for its "wait". The others stay free,
# so that a job that hangs can always be stopped.
_MAX_CONNECTIONS = 128
_MAX_WAITS = 64
_free_waits = threading.BoundedSemaphore(_MAX_WAITS)

_VERSIONED = re.compile(r"(/v[0-9]{1,2}\.[0-9]{1,3})?(/.*)")
_IMAGE = re.compile(r"/images/([^%?#]+)/json")
# Only full ids: a name or a short id could mean another container.
_CONTAINER = re.compile(r"/containers/([0-9a-f]{64})(/[a-z]+)?")

# Facts the app may read, and the part of the answer it gets.
_FACTS: dict[str, Callable[[Any], Any]] = {
    "/version": lambda answer: answer,
    "/info": lambda answer: {"MemTotal": answer.get("MemTotal")},
    "/containers/json": lambda answer: [{"Id": item.get("Id")} for item in answer],
}

# Calls on a container the filter created, and the parameters they may have.
_OWN_CONTAINER_CALLS: dict[tuple[str, str | None], frozenset[str]] = {
    ("GET", "/json"): frozenset(),
    ("GET", "/logs"): frozenset({"stdout", "stderr", "timestamps", "follow", "tail"}),
    ("POST", "/start"): frozenset(),
    ("POST", "/wait"): frozenset(),
    ("POST", "/kill"): frozenset(),
    ("DELETE", None): frozenset({"force", "v", "link"}),
}

# Ids of the containers this filter created and nobody removed yet. Empty after a
# restart: _remove_leftovers takes care of the earlier ones.
_own_containers: set[str] = set()


def _memory_only(answer: Any) -> dict[str, Any]:
    """Cut down the description of a container the filter did not create.

    The full one contains that container's passwords.
    """
    host = answer.get("HostConfig") or {}
    return {"Id": answer.get("Id"), "HostConfig": {"Memory": host.get("Memory")}}


def _clean_query(query: str, allowed: frozenset[str]) -> str:
    parameters = parse_qsl(query, keep_blank_values=True)
    names = [name for name, _ in parameters]
    if not allowed.issuperset(names) or len(set(names)) != len(names):
        raise Refused("a parameter is not allowed")
    return "?" + urlencode(parameters) if parameters else ""


def _upstream() -> tuple[str, int]:
    raw = os.environ.get("DOCKER_BROKER_UPSTREAM", "http://docker-proxy:2375")
    address = urlparse(raw if "://" in raw else f"http://{raw}")
    return address.hostname or "docker-proxy", address.port or 2375


def _ask_docker(method: str, target: str, body: bytes | None = None,
                timeout: float | None = None) -> tuple[int, str, bytes]:
    connection = HTTPConnection(*_upstream(), timeout=timeout or _QUICK_TIMEOUT)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request(method, target, body=body, headers=headers)
        response = connection.getresponse()
        return (response.status,
                response.getheader("Content-Type") or "application/json", response.read())
    finally:
        connection.close()


def _wait_for_container(target: str) -> tuple[int, str, bytes]:
    if not _free_waits.acquire(blocking=False):
        raise Refused("too many jobs are running")
    try:
        return _ask_docker("POST", target, timeout=_WAIT_TIMEOUT)
    finally:
        _free_waits.release()


def _find_leftovers() -> list[str]:
    """Return the containers that an earlier run of this filter started.

    Waits until Docker answers; without Docker the filter has no use.
    """
    query = urlencode({"all": "1", "filters": json.dumps({"label": ["=".join(own_label())]})})
    while True:
        try:
            status, _, answer = _ask_docker("GET", f"/containers/json?{query}")
            if status == 200:
                return [item["Id"] for item in json.loads(answer)]
            logger.warning("waiting for Docker: it answered %s", status)
        except Exception as exc:
            logger.warning("waiting for Docker: %s", exc)
        time.sleep(_RETRY_SECONDS)


def _remove_leftovers(containers: list[str]) -> None:
    """Remove these containers, trying again until all are gone.

    Their callers lost them when the filter stopped, so nobody else will.
    """
    pause = _RETRY_SECONDS
    while True:
        remaining = []
        for container in containers:
            try:
                answer: object = _ask_docker("DELETE", f"/containers/{container}?force=1")[0]
            except Exception as exc:
                answer = exc
            if answer not in (204, 404):
                logger.warning("leftover container %s not removed yet: %s", container[:12], answer)
                remaining.append(container)
        if not remaining:
            return
        containers = remaining
        time.sleep(pause)
        pause = min(pause * 2, 300)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "docker-broker/2.0"
    timeout = 30  # seconds without data from the caller, not the wait for Docker

    def log_message(self, fmt: str, *args: object) -> None:
        logger.info("%s %s", self.address_string(), fmt % args)

    def _respond(self, code: int, payload: bytes, content_type: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _respond_error(self, code: int, message: str) -> None:
        self._respond(code, json.dumps({"message": f"docker-broker: {message}"}).encode())

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length", "0")
        if (self.headers.get("Transfer-Encoding") or not length.isascii()
                or not length.isdigit() or int(length) > _MAX_BODY_BYTES):
            self.close_connection = True  # the rest of the body is still unread
            raise Refused("the body is too large or has no plain length")
        try:
            return self.rfile.read(int(length))
        except TimeoutError:
            self.close_connection = True
            raise Refused("the body did not arrive in time") from None

    def _pass_on(self, body: bytes) -> tuple[int, str, bytes]:
        """Check one request, send it to Docker, and return the answer."""
        path, _, query = self.path.partition("?")
        parts = _VERSIONED.fullmatch(path)
        if parts is None:
            raise Refused("this Docker call is not allowed")
        version, route = parts[1] or "", parts[2]

        if self.command == "POST" and route == "/containers/create":
            _clean_query(query, frozenset())
            cleaned = json.dumps(clean_create_body(body)).encode()
            status, content_type, answer = _ask_docker("POST", version + route, cleaned)
            if status == 201:
                _own_containers.add(json.loads(answer)["Id"])
            return status, content_type, answer

        container = _CONTAINER.fullmatch(route)
        if container and container[1] in _own_containers:
            allowed = _OWN_CONTAINER_CALLS.get((self.command, container[2]))
            if allowed is None:
                raise Refused("this container call is not allowed")
            target = version + route + _clean_query(query, allowed)
            if container[2] == "/wait":
                return _wait_for_container(target)
            if dict(parse_qsl(query)).get("follow", "0") != "0":
                raise Refused("a log can be read, not followed")
            answer = _ask_docker(self.command, target)
            if self.command == "DELETE" and answer[0] in (204, 404):
                _own_containers.discard(container[1])
            return answer

        shorten = _FACTS.get(route)
        if container and container[2] == "/json":
            shorten = _memory_only
        image = _IMAGE.fullmatch(route)
        if image and is_allowed_image(image[1]):
            shorten = _FACTS["/version"]
        if self.command != "GET" or shorten is None:
            raise Refused("this Docker call is not allowed")
        status, content_type, answer = _ask_docker(
            "GET", version + route + _clean_query(query, frozenset()))
        if status == 200:
            answer = json.dumps(shorten(json.loads(answer))).encode()
        return status, content_type, answer

    def _handle(self) -> None:
        try:
            status, content_type, answer = self._pass_on(self._read_body())
        except Refused as exc:
            logger.warning("REFUSED %s %s: %s", self.command, self.path[:200], exc)
            return self._respond_error(403, f"refused: {exc}")
        except Exception as exc:  # Docker out of reach, or an answer we cannot read
            logger.warning("no usable answer from Docker: %s", exc)
            return self._respond_error(502, f"no usable answer from Docker: {exc}")
        self._respond(status, answer, content_type)

    do_GET = do_POST = do_DELETE = _handle


class _Server(ThreadingHTTPServer):
    """Hangs up on callers beyond _MAX_CONNECTIONS at a time."""

    def __init__(self, *args: Any) -> None:
        self._free = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(blocking=False):
            logger.warning("REFUSED a connection: %d are open already", _MAX_CONNECTIONS)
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


def main() -> int:
    """Run the filter until it is stopped."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s docker_broker %(levelname)s %(message)s",
    )
    if not os.environ.get("DOCKER_BROKER_OWNER"):
        logger.error("DOCKER_BROKER_OWNER must name this installation")
        return 1
    leftovers = _find_leftovers()  # before new containers can start
    threading.Thread(target=_remove_leftovers, args=(leftovers,), daemon=True).start()
    host, _, port = os.environ.get("DOCKER_BROKER_LISTEN", "0.0.0.0:2375").rpartition(":")
    server = _Server((host or "0.0.0.0", int(port)), _Handler)
    logger.info("docker-broker listening on %s:%s, Docker at %s:%d, images: %s",
                host, port, *_upstream(), ", ".join(image_allowlist()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        server.server_close()
    return 0
