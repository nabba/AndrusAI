"""Tests for the Docker filter between the gateway and Docker.

No Docker needed: a small fake Docker stands behind the real filter. Every way
around the filter that the December 2026 review found has a test here.
"""
from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from app.docker_broker import server as broker_server
from app.docker_broker.policy import Refused, clean_create_body

REPO = Path(__file__).resolve().parent.parent
CREATED = "a" * 64
FOREIGN = "b" * 64
OWN_LABEL = "botarmy.docker-broker"


@pytest.fixture(autouse=True)
def installation(monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_BROKER_OWNER", "crewai-team")


def _evolver_body() -> dict:
    """The shape evolver_spawn.build_create_payload produces."""
    return {
        "Image": "botarmy-evolver:latest",
        "Env": ["AAI_EVOLVE_JOB={}"],
        "Tty": True,
        "Labels": {"app": "botarmy-evolver"},
        "HostConfig": {
            "AutoRemove": False,
            "NetworkMode": "none",
            "Memory": 4 * 1024**3,
            "PidsLimit": 512,
            "SecurityOpt": ["no-new-privileges:true"],
            "OomScoreAdj": 900,
        },
    }


def _marked_evolver_body() -> dict:
    """The same body as Docker gets it: with the filter's own label."""
    return {**_evolver_body(), "Labels": {"app": "botarmy-evolver", OWN_LABEL: "crewai-team"}}


# ── What a container may look like ───────────────────────────────────────────

def test_the_evolver_body_passes_and_gets_the_filters_label():
    assert clean_create_body(json.dumps(_evolver_body()).encode()) == _marked_evolver_body()


@pytest.mark.parametrize("host_config", [
    {"Binds": ["/:/host"]},
    {"binds": ["/:/host"]},  # Docker ignores case
    {"Mounts": [{"Type": "bind", "Source": "/", "Target": "/host"}]},
    {"VolumesFrom": ["crewai-team-gateway-1"]},
    {"Privileged": True},
    {"PidMode": "host"},
    {"NetworkMode": "host"},
    {"NetworkMode": "container:abc"},
    {"NetworkMode": "crewai-team_internal"},
    {"NetworkMode": "crewai-team_docker-api"},
    {"UsernsMode": "host"},
    {"CgroupnsMode": "host"},
    {"UTSMode": "host"},
    {"IpcMode": "host"},
    {"CapAdd": ["SYS_ADMIN"]},
    {"Devices": [{"PathOnHost": "/dev/sda", "PathInContainer": "/dev/sda"}]},
    {"DeviceRequests": [{"Driver": "nvidia", "Count": -1}]},
    {"Sysctls": {"kernel.shm_rmid_forced": "1"}},
    {"SecurityOpt": ["seccomp=unconfined"]},
    {"SecurityOpt": ["no-new-privileges:true", "apparmor:unconfined"]},
    {"ExtraHosts": ["example.com:127.0.0.1"]},
    {"PortBindings": {"80/tcp": [{"HostPort": "8765"}]}},
    {"OomScoreAdj": -1000},
])
def test_dangerous_host_settings_are_refused(host_config):
    body = _evolver_body()
    body["HostConfig"].update(host_config)
    with pytest.raises(Refused):
        clean_create_body(json.dumps(body).encode())


@pytest.mark.parametrize("fields", [
    {"hostconfig": {"Binds": ["/:/host"]}},
    {"NetworkingConfig": {"EndpointsConfig": {"crewai-team_internal": {}}}},
    {"Volumes": {"/data": {}}},
    {"User": "root"},
    {"Labels": {"com.docker.compose.project": "crewai-team"}},
    {"Labels": {"app": "x", OWN_LABEL: "no"}},
    {"Image": "alpine:latest"},
    {"Image": "ollama/ollama:0.5.4"},
    {"Image": "botarmy-evolver-evil:latest"},
    {"Image": "botarmy-evolver/evil:latest"},
    {"Image": "botarmy-evolver:latest\n"},
    {"Image": None},
])
def test_other_unlisted_settings_are_refused(fields):
    with pytest.raises(Refused):
        clean_create_body(json.dumps({**_evolver_body(), **fields}).encode())


@pytest.mark.parametrize("raw", [
    b'{"Image":"botarmy-evolver","HostConfig":{"Privileged":true},"HostConfig":{}}',
    b'{"Image":"botarmy-evolver","HostConfig":{"Memory":1,"Memory":2}}',
    b'[]', b'', b'not json', b'{"Image":"botarmy-evolver","HostConfig":[1]}',
])
def test_repeated_or_broken_bodies_are_refused(raw):
    with pytest.raises(Refused):
        clean_create_body(raw)


def test_no_new_privileges_is_always_added():
    cleaned = clean_create_body(b'{"Image":"crewai-sandbox"}')
    assert cleaned["HostConfig"]["SecurityOpt"] == ["no-new-privileges:true"]


def test_the_image_list_can_be_changed(monkeypatch):
    monkeypatch.setenv("DOCKER_BROKER_IMAGE_ALLOWLIST", "my/image")
    assert clean_create_body(b'{"Image":"my/image:1"}')["Image"] == "my/image:1"
    with pytest.raises(Refused):
        clean_create_body(b'{"Image":"botarmy-evolver"}')


# ── The filter itself, with a fake Docker behind it ──────────────────────────

class _FakeDocker(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, bytes, dict[str, str]]] = []
    labels: dict[str, dict[str, str]] = {}  # of the containers created here
    refused_removals = 0
    slow_seconds = 0.0

    def log_message(self, *args: object) -> None:
        pass

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _FakeDocker.seen.append((self.command, self.path, body, dict(self.headers)))
        path = self.path.split("?")[0]
        if path.endswith(("/wait", "/version")):
            time.sleep(_FakeDocker.slow_seconds)
        status, answer = 200, {"StatusCode": 0, "MemTotal": 1, "Name": "the-mac"}
        if path.endswith("/containers/create"):
            _FakeDocker.labels[CREATED] = json.loads(body).get("Labels") or {}
            status, answer = 201, {"Id": CREATED, "Warnings": []}
        elif path.endswith("/containers/json") and "filters" in self.path:
            query = parse_qs(urlparse(self.path).query)
            wanted = json.loads(query["filters"][0])["label"]
            answer = [{"Id": name} for name, labels in _FakeDocker.labels.items()
                      if query.get("all") == ["1"]
                      and set(wanted) <= {f"{key}={value}" for key, value in labels.items()}]
        elif path.endswith("/containers/json"):
            answer = [{"Id": FOREIGN, "Names": ["/gateway"], "Labels": {"secret": "x"}}]
        elif path.endswith(f"/{FOREIGN}/json"):
            answer = {"Id": FOREIGN, "Config": {"Env": ["PASSWORD=x"]},
                      "HostConfig": {"Memory": 7, "Binds": ["/x"]}}
        elif self.command == "DELETE" and _FakeDocker.refused_removals:
            _FakeDocker.refused_removals -= 1
            status, answer = 500, {"message": "try later"}
        elif self.command == "DELETE":
            status, answer = 204, None
        payload = b"" if answer is None else json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = do_PUT = do_HEAD = _answer


@pytest.fixture
def broker(monkeypatch) -> Iterator[int]:
    _FakeDocker.seen.clear()
    _FakeDocker.labels.clear()
    monkeypatch.setattr(broker_server, "_own_containers", set())
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _FakeDocker),
               broker_server._Server(("127.0.0.1", 0), broker_server._Handler)]
    for server in servers:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", f"http://127.0.0.1:{servers[0].server_port}")
    yield servers[1].server_port
    for server in servers:
        server.shutdown()
        server.server_close()


def _ask(port: int, method: str, path: str, body: object = None, **headers: str) -> tuple[int, bytes]:
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    raw = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    connection.request(method, path, body=raw, headers=headers)
    response = connection.getresponse()
    answer = response.read()
    connection.close()
    return response.status, answer


def test_the_whole_life_of_an_own_container(broker):
    assert _ask(broker, "POST", "/containers/create", _evolver_body())[0] == 201
    own = f"/containers/{CREATED}"
    assert _ask(broker, "POST", f"{own}/start")[0] == 200
    assert _ask(broker, "POST", f"/v1.43{own}/wait")[0] == 200
    assert _ask(broker, "GET", f"{own}/logs?stdout=1&stderr=1")[0] == 200
    assert _ask(broker, "GET", f"{own}/json")[0] == 200
    assert _ask(broker, "POST", f"{own}/kill")[0] == 200
    assert _ask(broker, "DELETE", f"{own}?force=1")[0] == 204
    assert _ask(broker, "POST", f"{own}/start")[0] == 403, "removed containers are forgotten"
    assert [path for _, path, _, _ in _FakeDocker.seen][3] == f"{own}/logs?stdout=1&stderr=1"


def test_docker_gets_the_rebuilt_body_and_none_of_the_callers_headers(broker):
    body = {**_evolver_body(), "User": None}
    _ask(broker, "POST", "/containers/create", body, **{"X-Registry-Auth": "x"})
    _, _, sent, headers = _FakeDocker.seen[0]
    assert json.loads(sent) == _marked_evolver_body()
    assert "X-Registry-Auth" not in headers


@pytest.mark.parametrize("method,path", [
    ("POST", "/containers/%63reate"),
    ("POST", "http://docker/containers/create"),
    ("POST", "/containers/create/"),
    ("POST", "/containers/create?name=gateway"),
    ("POST", "/v1.43/../containers/create"),
    ("POST", "/images/create?fromImage=alpine"),
    ("POST", "/build"),
    ("POST", "/commit"),
    ("POST", "/networks/create"),
    ("POST", "/containers/prune"),
    ("GET", "/events"),
    ("GET", "/images/json"),
    ("GET", "/images/alpine/json"),
    ("GET", f"/containers/{FOREIGN}/logs?stdout=1"),
    ("GET", f"/containers/{FOREIGN}/archive?path=/"),
    ("POST", f"/containers/{FOREIGN}/start"),
    ("POST", f"/containers/{FOREIGN}/exec"),
    ("POST", f"/containers/{FOREIGN}/kill"),
    ("DELETE", f"/containers/{FOREIGN}?force=1"),
    ("POST", "/containers/docker-proxy/stop"),
    ("GET", "/containers/docker-proxy/json"),
])
def test_other_calls_never_reach_docker(broker, method, path):
    assert _ask(broker, method, path, _evolver_body() if method == "POST" else None)[0] == 403
    assert _FakeDocker.seen == []


def test_an_own_container_cannot_be_changed_or_entered(broker):
    _ask(broker, "POST", "/containers/create", _evolver_body())
    for method, call in [("POST", "exec"), ("POST", "update"), ("POST", "rename"),
                         ("GET", "archive"), ("POST", "start?detachKeys=x"),
                         ("GET", "logs?follow=1&follow=0")]:
        assert _ask(broker, method, f"/containers/{CREATED}/{call}")[0] == 403, call
    assert _ask(broker, "PUT", f"/containers/{CREATED}/archive?path=/", b"x")[0] == 501
    assert len(_FakeDocker.seen) == 1


def test_a_refused_create_never_reaches_docker(broker):
    body = _evolver_body()
    body["HostConfig"]["Binds"] = ["/:/host"]
    for path in ("/containers/create", "/v1.43/containers/create", "//containers/create"):
        status, answer = _ask(broker, "POST", path, body)
        assert status == 403 and b"Binds" in answer
    assert _FakeDocker.seen == []


def test_facts_leave_out_other_containers_secrets(broker):
    assert _ask(broker, "GET", "/version")[0] == 200
    assert _ask(broker, "GET", "/images/botarmy-evolver:latest/json")[0] == 200
    assert json.loads(_ask(broker, "GET", "/info")[1]) == {"MemTotal": 1}
    assert json.loads(_ask(broker, "GET", "/containers/json")[1]) == [{"Id": FOREIGN}]
    assert json.loads(_ask(broker, "GET", f"/containers/{FOREIGN}/json")[1]) == {
        "Id": FOREIGN, "HostConfig": {"Memory": 7}}


def test_a_body_without_a_plain_length_is_refused(broker):
    for headers in ({"Content-Length": "999999999"}, {"Content-Length": "+5"},
                    {"Transfer-Encoding": "chunked"}):
        assert _ask(broker, "POST", "/containers/create", b"", **headers)[0] == 403
    assert _FakeDocker.seen == []


@pytest.mark.parametrize("sent", [
    b"", b"POST /containers/create HTTP/1.1\r\nContent-Length: 9\r\n\r\n{"])
def test_a_silent_caller_is_cut_off(broker, monkeypatch, sent):
    assert 0 < broker_server._Handler.timeout <= 60
    monkeypatch.setattr(broker_server._Handler, "timeout", 0.05)
    with socket.create_connection(("127.0.0.1", broker), timeout=5) as caller:
        caller.sendall(sent)
        answer = b"".join(iter(lambda: caller.recv(4096), b""))  # until it hangs up
    assert answer.startswith(b"HTTP/1.1 403") if sent else answer == b""
    assert _FakeDocker.seen == []


def test_a_job_may_run_longer_than_a_caller_may_be_silent(broker, monkeypatch):
    _ask(broker, "POST", "/containers/create", _evolver_body())
    monkeypatch.setattr(broker_server._Handler, "timeout", 0.05)
    monkeypatch.setattr(broker_server, "_QUICK_TIMEOUT", 0.05)
    monkeypatch.setattr(_FakeDocker, "slow_seconds", 0.3)
    assert _ask(broker, "POST", f"/containers/{CREATED}/wait")[0] == 200
    assert _ask(broker, "GET", "/version")[0] == 502, "other calls do not wait for a stuck Docker"


def test_waiting_jobs_always_leave_room_to_stop_one(broker, monkeypatch):
    assert broker_server._MAX_WAITS <= broker_server._MAX_CONNECTIONS / 2
    waits = threading.BoundedSemaphore(1)
    monkeypatch.setattr(broker_server, "_free_waits", waits)
    monkeypatch.setattr(_FakeDocker, "slow_seconds", 0.5)
    _ask(broker, "POST", "/containers/create", _evolver_body())
    own, first = f"/containers/{CREATED}", []
    job = threading.Thread(target=lambda: first.append(_ask(broker, "POST", f"{own}/wait")[0]))
    job.start()
    deadline = time.monotonic() + 5
    while waits._value and time.monotonic() < deadline:
        time.sleep(0.01)
    status, answer = _ask(broker, "POST", f"{own}/wait")
    assert status == 403 and b"too many jobs" in answer
    assert _ask(broker, "POST", f"{own}/kill")[0] == 200 and first == []
    job.join(5)
    assert first == [200] and _ask(broker, "POST", f"{own}/wait")[0] == 200


def test_a_log_is_read_but_not_followed(broker):
    """Following holds a connection until the job ends, like a wait."""
    _ask(broker, "POST", "/containers/create", _evolver_body())
    logs = f"/containers/{CREATED}/logs?stdout=1&stderr=1&timestamps=0&tail=all&follow="
    assert _ask(broker, "GET", logs + "0")[0] == 200  # as the Docker library asks
    for value in ("1", "true", "00", ""):
        assert _ask(broker, "GET", logs + value)[0] == (403 if value else 200), value


def test_callers_beyond_the_limit_are_turned_away_until_others_leave(monkeypatch):
    monkeypatch.setattr(broker_server, "_MAX_CONNECTIONS", 2)
    server = broker_server._Server(("127.0.0.1", 0), broker_server._Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    callers = []
    try:
        for _ in range(3):  # more than once: every place is given back
            callers = [socket.create_connection(server.server_address, timeout=5)
                       for _ in range(3)]
            assert callers[2].recv(1) == b""
            callers[0].setblocking(False)
            with pytest.raises(BlockingIOError):
                callers[0].recv(1)
            for caller in callers:
                caller.close()
            deadline = time.monotonic() + 5
            while server._free._value < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server._free._value == 2
    finally:
        for caller in callers:
            caller.close()
        server.shutdown()
        server.server_close()


def test_a_restart_finds_only_what_this_installation_started(broker, monkeypatch):
    _ask(broker, "POST", "/containers/create", _evolver_body())
    _FakeDocker.labels["d" * 64] = {OWN_LABEL: "crewai-team-copy"}
    _FakeDocker.labels[FOREIGN] = {"app": "botarmy-evolver"}

    # The filter starts again while Docker is still out of reach.
    docker = broker_server.os.environ["DOCKER_BROKER_UPSTREAM"]
    monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", "http://127.0.0.1:1")
    monkeypatch.setattr(broker_server.time, "sleep",
                        lambda _: monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", docker))
    assert broker_server._find_leftovers() == [CREATED]


def test_leftovers_are_removed_even_if_docker_refuses_at_first(broker, monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(broker_server.time, "sleep", pauses.append)
    monkeypatch.setattr(_FakeDocker, "refused_removals", 2)
    broker_server._remove_leftovers([CREATED, FOREIGN])
    # Both are refused once, then both go.
    assert [(method, path) for method, path, _, _ in _FakeDocker.seen] == [
        ("DELETE", f"/containers/{name}?force=1") for name in (CREATED, FOREIGN) * 2]
    assert len(pauses) == 1


def test_leftovers_are_found_before_new_containers_can_start(monkeypatch):
    order: list[object] = []
    removed = threading.Event()

    class _Server:
        def __init__(self, *args: object) -> None:
            order.append("listen")

        def serve_forever(self) -> None: ...

        def server_close(self) -> None: ...

    monkeypatch.setattr(broker_server, "_Server", _Server)
    monkeypatch.setattr(broker_server, "_find_leftovers", lambda: order.append("find") or [CREATED])
    monkeypatch.setattr(broker_server, "_remove_leftovers",
                        lambda containers: containers == [CREATED] and removed.set())
    assert broker_server.main() == 0
    assert order == ["find", "listen"] and removed.wait(5)

    monkeypatch.setenv("DOCKER_BROKER_OWNER", "")
    assert broker_server.main() == 1 and len(order) == 2, "never without a name"


@pytest.mark.parametrize("address", ["http://custom-proxy:12375", "custom-proxy:12375"])
def test_dockers_address_works_with_and_without_http(monkeypatch, address):
    monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", address)
    assert broker_server._upstream() == ("custom-proxy", 12375)


def test_docker_out_of_reach_is_an_error_not_an_opening(broker, monkeypatch):
    monkeypatch.setenv("DOCKER_BROKER_UPSTREAM", "http://127.0.0.1:1")
    assert _ask(broker, "GET", "/version")[0] == 502


# ── The filter has to be the only way ────────────────────────────────────────

def test_compose_gives_the_filter_its_name_and_the_image_list():
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    # Docker refuses a second container of the same name, so there is one filter.
    assert services["docker-broker"]["container_name"] == "${COMPOSE_PROJECT_NAME}-docker-broker"
    settings = services["docker-broker"]["environment"]
    assert settings["DOCKER_BROKER_OWNER"] == "${COMPOSE_PROJECT_NAME}"
    assert settings["DOCKER_BROKER_IMAGE_ALLOWLIST"] == "${DOCKER_BROKER_IMAGE_ALLOWLIST:-}"


def test_compose_leaves_the_filter_as_the_only_way_to_docker():
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    on_docker_network = {name for name, service in services.items()
                         if "docker-api" in (service.get("networks") or [])}
    with_docker_socket = {name for name, service in services.items()
                          if "docker.sock" in str(service.get("volumes"))}
    assert on_docker_network == {"docker-proxy", "docker-broker"}
    assert services["docker-proxy"]["networks"] == ["docker-api"]
    assert with_docker_socket == {"docker-proxy"}
    assert "profiles" not in services["docker-broker"], "the filter must always run"
    for name in ("gateway", "worker"):
        assert services[name]["environment"]["DOCKER_HOST"] == "tcp://docker-broker:2375"
