"""
Host Bridge Service — Controlled external resource access for containerized agents.

Runs NATIVELY on macOS host (not in Docker). Agents in Docker connect via
host.docker.internal:9100. Same pattern as signal-cli host service.

Every external interaction passes through explicit capability gating:
  - Per-agent capability tokens with scoped permissions
  - Path/host allowlists enforced at infrastructure level
  - 4-tier risk escalation (LOW → MEDIUM → HIGH → CRITICAL)
  - Commands run without asking only if command_policy.py lists them exactly;
    every other command needs the owner's approval via Signal
  - No agent may write files that this Mac runs by itself or that set up Docker
    (_is_off_limits)
  - Every action audit-logged to ~/.crewai-bridge/audit.jsonl
  - File-based kill switch: touch ~/.crewai-bridge/KILL stops everything,
    deleting the file resumes. Nothing on the network can do either

Safety invariant: Self-Improver's allowed_paths NEVER include SOUL.md,
philosophical RAG, capability config, or bridge code. Enforced by path
exclusion in capabilities.json, not by agent self-restraint.

Start: python host_bridge/main.py
Or:    launchctl load host_bridge/com.crewai.bridge.plist
"""

import ast
import contextlib
import hmac
import importlib.util
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import IO, Iterator, Optional

from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("host_bridge")

# ── Configuration ─────────────────────────────────────────────────────────────

BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "9100"))
BRIDGE_DIR = Path.home() / ".crewai-bridge"
AUDIT_LOG_PATH = BRIDGE_DIR / "audit.jsonl"
CAPABILITY_STORE_PATH = BRIDGE_DIR / "capabilities.json"
KILL_SWITCH_PATH = BRIDGE_DIR / "KILL"

APPROVAL_SECRET_PATH = BRIDGE_DIR / "approval_secret"

# Fallback: look for capabilities.json next to this script
REPO_CAPABILITY_PATH = Path(__file__).parent / "capabilities.json"

REPO_ROOT = Path(__file__).resolve().parent.parent

BRIDGE_DIR.mkdir(parents=True, exist_ok=True)


def _load_file(path: Path) -> ModuleType:
    """Load a module from exactly this file, never from sys.path."""
    spec = importlib.util.spec_from_file_location(f"host_bridge_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


command_policy = _load_file(REPO_ROOT / "host_bridge" / "command_policy.py")
signal_gate = _load_file(REPO_ROOT / "signal" / "signal_gate.py")


# ── Risk Tiers ────────────────────────────────────────────────────────────────

class RiskTier(str, Enum):
    LOW = "low"           # Read-only, no side effects
    MEDIUM = "medium"     # Write operations, bounded scope
    HIGH = "high"         # Process execution, network mutation
    CRITICAL = "critical" # Requires human approval via Signal

RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


# ── Capability Model ──────────────────────────────────────────────────────────

class Capability(BaseModel):
    agent_id: str
    token: str
    allowed_actions: list[str]       # e.g. ["filesystem.read", "network.http"]
    allowed_paths: list[str] = []    # glob patterns for filesystem
    blocked_paths: list[str] = []    # explicit exclusions (safety)
    allowed_hosts: list[str] = []    # for network requests
    max_requests_per_minute: int = 30
    risk_ceiling: str = "medium"     # max risk tier without escalation


# ── State ─────────────────────────────────────────────────────────────────────

_capabilities: dict[str, Capability] = {}
_rate_tracker: dict[str, list[float]] = {}
_pending_approvals: dict[str, Optional[bool]] = {}  # approval_id → True/False/None


# ── Capability loading ────────────────────────────────────────────────────────

def load_capabilities():
    global _capabilities
    # Try home dir first, then repo dir
    for path in [CAPABILITY_STORE_PATH, REPO_CAPABILITY_PATH]:
        if path.exists():
            try:
                data = json.loads(path.read_text())
                for cap_data in data:
                    cap = Capability(**cap_data)
                    _capabilities[cap.token] = cap
                logger.info(f"Loaded {len(_capabilities)} capability tokens from {path}")
                return
            except Exception as e:
                logger.error(f"Failed to load capabilities from {path}: {e}")
    logger.warning("No capabilities.json found — bridge will reject all requests")


def get_capability(token: str) -> Capability:
    cap = _capabilities.get(token)
    if not cap:
        raise HTTPException(status_code=403, detail="Invalid capability token")
    return cap


def check_permission(cap: Capability, action: str):
    if action not in cap.allowed_actions and "*" not in cap.allowed_actions:
        raise HTTPException(
            status_code=403,
            detail=f"Agent '{cap.agent_id}' not authorized for: {action}"
        )


def check_risk_tier(cap: Capability, required_tier: str):
    if RISK_ORDER.get(cap.risk_ceiling, 0) < RISK_ORDER.get(required_tier, 0):
        raise HTTPException(
            status_code=403,
            detail=f"Action requires {required_tier} risk tier; agent has {cap.risk_ceiling}"
        )


def check_path(cap: Capability, target_path: str) -> Path:
    """Validate path against allowed_paths and blocked_paths; return the real path.

    Callers must use the returned path. Looking up ``target_path`` again could
    lead elsewhere, if a symlink in it was swapped after this check.

    SECURITY: Uses Path.relative_to() instead of startswith() to prevent
    symlink-based path traversal. resolve() follows symlinks, then
    relative_to() verifies the resolved path is actually under the allowed dir.
    """
    resolved = Path(target_path).resolve()

    # Blocked paths always win (safety-critical). Compared without regard to
    # case, because on macOS "Host_Bridge/x" and "host_bridge/x" are one file.
    folded = Path(str(resolved).casefold())
    for blocked in cap.blocked_paths:
        blocked_dir = Path(blocked.rstrip("*").casefold())
        try:
            folded.relative_to(blocked_dir)
            raise HTTPException(status_code=403, detail=f"Path blocked for agent '{cap.agent_id}'")
        except ValueError:
            pass  # Not under this blocked path — good

    # Check allowed paths
    if not cap.allowed_paths:
        raise HTTPException(status_code=403, detail="No filesystem paths allowed")

    for allowed in cap.allowed_paths:
        allowed_dir = Path(allowed.rstrip("*"))
        try:
            resolved.relative_to(allowed_dir)
            return resolved  # Path is under an allowed directory
        except ValueError:
            continue  # Not under this allowed path

    raise HTTPException(status_code=403, detail=f"Path not in allowed paths for agent '{cap.agent_id}'")


# ── Rate Limiter ──────────────────────────────────────────────────────────────

def check_rate_limit(cap: Capability):
    now = time.time()
    key = cap.token
    timestamps = _rate_tracker.get(key, [])
    timestamps = [t for t in timestamps if now - t < 60.0]
    if len(timestamps) >= cap.max_requests_per_minute:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    timestamps.append(now)
    _rate_tracker[key] = timestamps


# ── Kill Switch ───────────────────────────────────────────────────────────────

def check_kill_switch():
    if KILL_SWITCH_PATH.exists():
        raise HTTPException(status_code=503, detail="Kill switch activated — all operations halted")


# ── Audit Logger ──────────────────────────────────────────────────────────────

def audit_log(agent_id: str, action: str, details: dict, result: str):
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent_id": agent_id,
        "action": action,
        "details": {k: str(v)[:4000] for k, v in details.items()},
        "result": result,
    }
    try:
        with open(AUDIT_LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass
    logger.info(f"AUDIT: {agent_id}/{action} → {result}")


# ── Human Approval via Signal ─────────────────────────────────────────────────

APPROVAL_TIMEOUT_S = 300
APPROVAL_POLL_S = 1.0
# Each waiting approval holds one of the bridge's worker threads.
MAX_PENDING_APPROVALS = 3
# After a "no", the same agent may not ask again for this long, so it cannot
# wear the owner down with repeated requests.
REFUSAL_PAUSE_S = 300

_approval_lock = threading.Lock()
_waiting_agents: set[str] = set()
_paused_until: dict[str, float] = {}


def approval_secret() -> str:
    """Return the secret the Signal forwarder must present, creating it once.

    It exists only in a file readable by the Mac user. It is never logged,
    returned by an endpoint, or passed to a container.
    """
    try:
        fd = os.open(APPROVAL_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return APPROVAL_SECRET_PATH.read_text().strip()
    secret = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as f:
        f.write(secret)
    return secret


def _refusal_id(approval_id: str) -> str:
    """Return the id the owner uses to refuse a request.

    It differs from the id for "yes" and cannot be turned back into it, so
    somebody who intercepts a "no" still cannot approve the command.
    """
    return hmac.new(approval_secret().encode(), approval_id.encode(), "sha256").hexdigest()[:8]


def _send_to_owner(message: str) -> bool:
    """Send a Signal message to the owner. True only if signal-cli accepted it."""
    owner = os.getenv("SIGNAL_OWNER_NUMBER", "")
    if not owner:
        logger.error("No SIGNAL_OWNER_NUMBER set — cannot request approval")
        return False
    try:
        if signal_gate.in_use():
            reply = signal_gate.send(owner, message)
        else:
            import httpx
            signal_http = os.getenv("SIGNAL_HTTP_URL", "http://localhost:7583").rstrip("/")
            response = httpx.post(f"{signal_http}/api/v1/rpc", json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "send",
                "params": {"recipient": [owner], "message": message},
            }, timeout=15)
            response.raise_for_status()
            reply = response.json()
    except Exception as e:
        logger.error(f"Failed to send Signal approval request: {e}")
        return False
    if "error" in reply:
        logger.error(f"signal-cli refused the approval request: {reply['error']}")
        return False
    return True


def request_human_approval(agent_id: str, shown_command: str, folder: Optional[Path]) -> str:
    """Ask the owner on Signal whether to run one command, and wait.

    ``folder`` is None for a new empty folder. Returns "APPROVED",
    "DENIED_BY_HUMAN", "APPROVAL_TIMEOUT", "APPROVAL_NOT_SENT",
    "TOO_MANY_PENDING" or "PAUSED_AFTER_NO". Only "APPROVED" permits the run.
    """
    approval_id = secrets.token_hex(4)
    refusal_id = _refusal_id(approval_id)
    shown_folder = (
        f"{folder}\n⚠️ Agents may have changed files in this folder, and the "
        "command may run them."
        if folder else "a new empty temporary folder"
    )
    with _approval_lock:
        if time.monotonic() < _paused_until.get(agent_id, 0.0):
            return "PAUSED_AFTER_NO"
        if agent_id in _waiting_agents or len(_pending_approvals) >= MAX_PENDING_APPROVALS:
            return "TOO_MANY_PENDING"
        _waiting_agents.add(agent_id)
        _pending_approvals[approval_id] = None

    answer = None
    try:
        if not _send_to_owner(
            "🔐 COMMAND APPROVAL\n"
            f"Agent '{agent_id}' wants to run this on your Mac:\n"
            f"{shown_command}\n"
            f"Folder: {shown_folder}\n\n"
            f"Reply '{approval_id} yes' to run it once\n"
            f"Reply '{refusal_id} no' to refuse\n"
            f"No answer within {APPROVAL_TIMEOUT_S // 60} minutes means no."
        ):
            return "APPROVAL_NOT_SENT"
        deadline = time.monotonic() + APPROVAL_TIMEOUT_S
        while _pending_approvals[approval_id] is None and time.monotonic() < deadline:
            time.sleep(APPROVAL_POLL_S)
    finally:
        with _approval_lock:
            answer = _pending_approvals.pop(approval_id)
            _waiting_agents.discard(agent_id)
            if answer is False:
                _paused_until[agent_id] = time.monotonic() + REFUSAL_PAUSE_S

    if answer is None:
        return "APPROVAL_TIMEOUT"
    return "APPROVED" if answer else "DENIED_BY_HUMAN"


# ── FastAPI App ───────────────────────────────────────────────────────────────

app = FastAPI(title="CrewAI Host Bridge", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def authenticate(x_capability_token: str = Header(...)) -> Capability:
    check_kill_switch()
    cap = get_capability(x_capability_token)
    check_rate_limit(cap)
    return cap


@app.on_event("startup")
def startup():
    load_capabilities()
    approval_secret()
    logger.info(f"Host Bridge starting on port {BRIDGE_PORT}")
    logger.info(f"Kill switch path: {KILL_SWITCH_PATH}")
    logger.info(f"Audit log: {AUDIT_LOG_PATH}")


# ── Filesystem Endpoints ──────────────────────────────────────────────────────

class FileReadRequest(BaseModel):
    path: str
    encoding: str = "utf-8"
    max_bytes: int = Field(default=1_000_000, le=10_000_000)

class FileWriteRequest(BaseModel):
    path: str
    content: str
    encoding: str = "utf-8"
    create_dirs: bool = False

class FileListRequest(BaseModel):
    path: str
    pattern: str = "*"
    recursive: bool = False

@app.post("/filesystem/read")
def fs_read(req: FileReadRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "filesystem.read")
    target = check_path(cap, req.path)
    if not target.exists():
        audit_log(cap.agent_id, "filesystem.read", {"path": req.path}, "NOT_FOUND")
        raise HTTPException(status_code=404, detail="File not found")

    try:
        with _open_checked(target, "r", req.encoding) as f:
            content = f.read()[:req.max_bytes]
    except Exception as e:
        audit_log(cap.agent_id, "filesystem.read", {"path": req.path}, f"ERROR: {e}")
        raise HTTPException(status_code=500, detail=str(e)[:200])

    audit_log(cap.agent_id, "filesystem.read", {"path": req.path, "size": len(content)}, "OK")
    return {"content": content, "size": len(content), "path": str(target)}

# ``target`` below is already a real path, so a symlink in it means somebody
# swapped a folder after the path check. macOS can refuse symlinks anywhere in
# the path (O_NOFOLLOW_ANY; Python has no name for it), others only at the end.
_NO_SYMLINKS = 0x20000000 if sys.platform == "darwin" else os.O_NOFOLLOW


def _open_folder(folder: Path, create: bool = False) -> int:
    """Open a folder that check_path returned; OSError if a symlink is in it now.

    With ``create``, missing folders are made one inside the other, so a symlink
    that appears meanwhile cannot move them elsewhere.
    """
    missing: list[str] = []
    while create and not folder.exists():
        missing.append(folder.name)
        folder = folder.parent
    opened = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | _NO_SYMLINKS)
    for name in reversed(missing):
        try:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, dir_fd=opened)
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | _NO_SYMLINKS, dir_fd=opened)
        finally:
            os.close(opened)
        opened = inner
    return opened


@contextlib.contextmanager
def _pinned(folder: Path) -> Iterator[Path]:
    """Give another program a checked folder by its number instead of its path.

    A path could be swapped before that program opens it. macOS finds a folder by
    number under /.vol. Refuses if a symlink is in the path now.
    """
    try:
        opened = _open_folder(folder)
    except OSError as e:
        raise HTTPException(status_code=403, detail=f"Folder could not be opened: {e.strerror}")
    try:
        info = os.fstat(opened)
        yield Path(f"/.vol/{info.st_dev}/{info.st_ino}") if sys.platform == "darwin" else folder
    finally:
        os.close(opened)


def _open_checked(target: Path, mode: str, encoding: str, create_dirs: bool = False) -> IO[str]:
    """Open a file that check_path returned; OSError if a symlink is in its path now."""
    folder = _open_folder(target.parent, create_dirs)
    try:
        return open(target.name, mode, encoding=encoding, opener=lambda name, flags: os.open(
            name, flags | _NO_SYMLINKS, 0o666, dir_fd=folder))
    finally:
        os.close(folder)


# Inside the project, agents may write only in these folders. Everything else is
# something this Mac runs or Docker reads (scripts, the bridge, compose files,
# .venv), or a place where a new file would be picked up instead of the real
# one, such as compose.yaml or json.py in the project folder.
_WRITABLE_FOLDERS = (
    ("app",), ("docs",), ("tests",), ("wiki",), ("workspace",),
    ("dashboard-react", "src"), ("dashboard-react", "public"),
)
# Parts of app/ that agents may not write either: the browser history collector
# and what it loads run on this Mac, and docker_broker decides what containers
# may do. Only the name up to the first dot counts, because Python would load
# paths/ or paths.so instead of paths.py.
_PROTECTED_IN_APP = frozenset({"__init__", "paths", "browse", "docker_broker"})


def _read_protected_files() -> "frozenset[str]":
    """Return TIER_IMMUTABLE from app/auto_deployer.py without running that file.

    Raises if the list is not there, so the bridge never runs without it.
    """
    source = (REPO_ROOT / "app" / "auto_deployer.py").read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "TIER_IMMUTABLE":
            return frozenset(ast.literal_eval(node.value.args[0]))
    raise RuntimeError("app/auto_deployer.py has no TIER_IMMUTABLE list")


# Safety files no agent may change, read once when the bridge starts, and the
# fingerprints of them that deploy_gateway.sh records before each build.
_PROTECTED_FILES = frozenset(
    name.casefold() for name in _read_protected_files() | {"app/.tier3_baseline.json"})
_PROTECTED_MODULES = frozenset(
    name[:-len(".py")] for name in _PROTECTED_FILES if name.endswith(".py"))


def _is_protected(inside: "tuple[str, ...]") -> bool:
    """True for a protected file, or one that Python would load instead of it."""
    return "/".join(inside) in _PROTECTED_FILES or any(
        "/".join((*inside[:i], name.split(".")[0])) in _PROTECTED_MODULES
        for i, name in enumerate(inside)
    )


def _is_off_limits(target: Path) -> bool:
    """True for safety files, and files that let an agent choose what runs on this Mac.

    The second kind would get around the /execute approval. ``target`` must be a
    real path. The rule holds for every agent, whatever capabilities.json allows.
    """
    def folded(path: Path) -> Path:
        # On macOS "Scripts" and "scripts" are one folder.
        return Path(str(path).casefold())

    file, project, home = folded(target), folded(REPO_ROOT), folded(Path.home().resolve())
    # .git names programs that git runs. Python runs the compiled files in
    # __pycache__ without looking at the source next to them.
    if ".git" in file.parts or "__pycache__" in file.parts:
        return True
    if project in file.parents:
        inside = file.relative_to(project).parts
        if _is_protected(inside):
            return True
        if inside[0] == "app" and len(inside) > 1 and inside[1].split(".")[0] in _PROTECTED_IN_APP:
            return True
        return not any(
            len(inside) > len(folder) and inside[:len(folder)] == folder
            for folder in _WRITABLE_FOLDERS
        )
    if home in file.parents:
        # Shell and login settings, LaunchAgents, and the bridge's own folder.
        top = file.relative_to(home).parts[0]
        return top.startswith(".") or top == "library"
    return False


@app.post("/filesystem/write")
def fs_write(req: FileWriteRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "filesystem.write")
    check_risk_tier(cap, "medium")
    target = check_path(cap, req.path)
    if _is_off_limits(target):
        audit_log(cap.agent_id, "filesystem.write", {"path": req.path}, "BLOCKED")
        raise HTTPException(status_code=403, detail=(
            "Agents may not write this file: it is a safety file or can change what runs on the Mac. "
            "The owner has to change it by hand"))
    try:
        opened = _open_checked(target, "w", req.encoding, req.create_dirs)
    except OSError as e:
        audit_log(cap.agent_id, "filesystem.write", {"path": req.path}, f"ERROR: {e}")
        raise HTTPException(status_code=403, detail=f"File could not be opened: {e.strerror}")
    with opened as f:
        f.write(req.content)
    audit_log(cap.agent_id, "filesystem.write", {"path": req.path, "size": len(req.content)}, "OK")
    return {"written": len(req.content), "path": str(target)}

@app.post("/filesystem/list")
def fs_list(req: FileListRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "filesystem.list")
    target = check_path(cap, req.path)
    if req.recursive:
        files = [str(f) for f in target.rglob(req.pattern)]
    else:
        files = [str(f) for f in target.glob(req.pattern)]

    audit_log(cap.agent_id, "filesystem.list", {"path": req.path, "count": len(files)}, "OK")
    return {"files": files[:1000], "count": len(files)}

# ── Network Endpoints ─────────────────────────────────────────────────────────

class HttpRequest(BaseModel):
    method: str = "GET"
    url: str
    headers: dict = {}
    body: Optional[str] = None
    timeout: int = Field(default=30, le=120)

@app.post("/network/http")
def net_http(req: HttpRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "network.http")

    from urllib.parse import urlparse
    host = urlparse(req.url).hostname
    if cap.allowed_hosts and host not in cap.allowed_hosts and "*" not in cap.allowed_hosts:
        audit_log(cap.agent_id, "network.http", {"url": req.url}, "DENIED_HOST")
        raise HTTPException(status_code=403, detail=f"Host '{host}' not in allowed hosts")

    import httpx
    response = httpx.request(
        method=req.method, url=req.url,
        headers=req.headers, content=req.body,
        timeout=req.timeout,
    )

    audit_log(cap.agent_id, "network.http", {
        "method": req.method, "url": req.url, "status": response.status_code
    }, "OK")
    return {
        "status_code": response.status_code,
        "headers": dict(response.headers),
        "body": response.text[:100_000],
    }

class NetworkScanRequest(BaseModel):
    subnet: str = "192.168.1.0/24"
    ports: list[int] = [80, 443, 8080, 22]
    timeout: float = 2.0

@app.post("/network/scan")
def net_scan(req: NetworkScanRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "network.scan")
    check_risk_tier(cap, "high")

    import ipaddress
    results = []
    network = ipaddress.IPv4Network(req.subnet, strict=False)

    for ip in list(network.hosts())[:256]:
        ip_str = str(ip)
        for port in req.ports:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(req.timeout)
                if sock.connect_ex((ip_str, port)) == 0:
                    results.append({"ip": ip_str, "port": port, "status": "open"})
                sock.close()
            except Exception:
                pass

    audit_log(cap.agent_id, "network.scan", {"subnet": req.subnet, "found": len(results)}, "OK")
    return {"results": results, "scanned_subnet": req.subnet}

# ── Process Execution ─────────────────────────────────────────────────────────

class ExecuteRequest(BaseModel):
    command: list[str]
    working_dir: str = "/tmp"
    timeout: int = Field(default=30, le=300)
    env: dict = {}


_NOT_APPROVED_DETAIL = {
    "DENIED_BY_HUMAN": "The owner refused this command",
    "APPROVAL_TIMEOUT": "The owner did not answer in time, so the command was not run",
    "APPROVAL_NOT_SENT": "The owner could not be asked, so the command was not run",
    "TOO_MANY_PENDING": "Too many commands are already waiting for the owner",
    "PAUSED_AFTER_NO": "The owner just refused a command from this agent; try again later",
}

# One listed git step at a time, so the checks around it stay true while it runs.
_repo_lock = threading.Lock()


def _git_output(*args: str) -> str:
    """Return the output of a read-only git command in the project folder."""
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30, check=True,
    ).stdout


def _check_repo_step(cap: Capability, listed: "command_policy.ListedCommand") -> None:
    """Refuse a listed git step that touches files this agent may not change."""
    check_path(cap, str(REPO_ROOT))
    for name in listed.repo_files:
        file = REPO_ROOT / name
        check_path(cap, str(file))
        # Adding a folder that is itself a git repository would make later git
        # steps run programs named in that repository's own settings.
        if file.is_symlink() or not file.is_file():
            raise HTTPException(status_code=403, detail="Only a regular file can be added")
    if listed.reverted_commit:
        try:
            changed = _git_output("diff-tree", "--no-commit-id", "--name-only", "--no-renames",
                                  "--root", "-r", "-z", listed.reverted_commit)
        except (OSError, subprocess.SubprocessError):
            changed = ""
        names = [name for name in changed.split("\0") if name]
        if not names:
            raise HTTPException(status_code=403, detail="Cannot tell what this commit changed")
        for name in names:
            check_path(cap, str(REPO_ROOT / name))
            if _is_off_limits(REPO_ROOT / name):
                raise HTTPException(status_code=403, detail="This commit changed a protected file")


def _undo_swapped_add(names: "tuple[str, ...]") -> bool:
    """Undo a "git add" if a file was swapped for a repository after the check.

    Returns True if something had to be undone. Git marks a regular file with a
    mode that starts with 100.
    """
    swapped = [name for name in names if any(
        not line.startswith("100")
        for line in _git_output("ls-files", "-s", "--", name).splitlines()
    )]
    for name in swapped:
        _git_output("update-index", "--force-remove", "--", name)
    return bool(swapped)


def _requested_folder(cap: Capability, working_dir: str) -> Optional[Path]:
    """Check the folder an unlisted command asked for and return its real path.

    None means the default "/tmp", which becomes a fresh empty folder: files
    planted in the shared /tmp could otherwise change what a command does.
    """
    if working_dir == "/tmp":
        return None
    return check_path(cap, working_dir)


@app.post("/execute")
def execute(req: ExecuteRequest, cap: Capability = Depends(authenticate)):
    """Run one command: at once if it is listed, otherwise after the owner's yes."""
    check_permission(cap, "execute")
    check_risk_tier(cap, "high")

    def refuse(result: str, detail: str, status_code: int = 403) -> HTTPException:
        audit_log(cap.agent_id, "execute",
                  {"cmd": req.command, "dir": req.working_dir}, result)
        return HTTPException(status_code=status_code, detail=detail)

    if not req.command or not req.command[0] or any(
        "\0" in text for text in (*req.command, req.working_dir)
    ):
        raise refuse("INVALID", "Command is empty or malformed", 400)
    if req.env:
        # PATH, GIT_SSH_COMMAND and similar would change what a command runs.
        raise refuse("BLOCKED_ENV", "Commands cannot change environment settings")

    listed = command_policy.match_listed(cap.agent_id, req.command)
    if listed and listed.in_repo and Path(req.working_dir).resolve() != REPO_ROOT:
        listed = None

    try:
        if listed:
            command, authority = list(listed.argv), f"listed:{listed.rule}"
            folder = REPO_ROOT if listed.in_repo else None
        else:
            command, authority = list(req.command), "owner"
            folder = _requested_folder(cap, req.working_dir)
    except HTTPException as e:
        raise refuse("BLOCKED_PATH", e.detail)

    if not listed:
        if command_policy.is_blocked(command):
            raise refuse("BLOCKED", "Command blocked by safety filter")
        shown = command_policy.describe(command)
        folder_text = str(folder or "")
        if shown is None or len(folder_text) > 300 or not command_policy.is_readable(folder_text):
            raise refuse("NOT_SHOWABLE", "Command is too long or has unusual characters, "
                                         "so the owner cannot check it")
        outcome = request_human_approval(cap.agent_id, shown, folder)
        if outcome != "APPROVED":
            raise refuse(outcome, _NOT_APPROVED_DETAIL[outcome])
        # The wait can take minutes: check again what may have changed since.
        if folder and Path(req.working_dir).resolve() != folder:
            raise refuse("BLOCKED_PATH", "The folder changed while waiting for approval")

    in_repo = bool(listed and listed.in_repo)
    # app/bridge_client.py waits this long for the owner and then gives up, so a
    # step that has not started by then must not run any more.
    if in_repo and not _repo_lock.acquire(timeout=APPROVAL_TIMEOUT_S):
        raise refuse("BUSY", "Other git steps took too long, so this one was not run")
    try:
        # Waiting for the owner or for the lock can take minutes.
        check_kill_switch()
        # Not inside BRIDGE_DIR: ".." would then lead to the approval secret.
        empty_folder = None if folder else tempfile.mkdtemp(prefix="crewai-bridge-")
        try:
            if in_repo:
                _check_repo_step(cap, listed)
            try:
                with (_pinned(folder) if folder and not listed
                      else contextlib.nullcontext(folder or empty_folder)) as start:
                    result = subprocess.run(
                        command, capture_output=True, text=True, errors="replace",
                        timeout=req.timeout, cwd=start,
                    )
            finally:
                swapped = bool(listed) and _undo_swapped_add(listed.repo_files)
            if swapped:
                raise HTTPException(status_code=403, detail="Only a regular file can be added")
        except HTTPException as e:
            raise refuse("BLOCKED_PATH", e.detail)
        except subprocess.TimeoutExpired:
            raise refuse("TIMEOUT", "Command timed out", 408)
        except (OSError, ValueError, subprocess.CalledProcessError) as e:
            raise refuse("NOT_STARTED", f"Command could not be started: {e}"[:200], 500)
        finally:
            if empty_folder:
                shutil.rmtree(empty_folder, ignore_errors=True)
    finally:
        if in_repo:
            _repo_lock.release()

    audit_log(cap.agent_id, "execute", {
        "cmd": req.command, "dir": folder or "empty", "authority": authority,
        "returncode": result.returncode,
    }, "OK")
    return {
        "stdout": result.stdout[:50_000],
        "stderr": result.stderr[:10_000],
        "returncode": result.returncode,
    }

# ── GPU/Ollama Proxy ──────────────────────────────────────────────────────────

class GpuInferenceRequest(BaseModel):
    model: str = "qwen3:30b-a3b"
    prompt: str
    system: str = ""
    temperature: float = 0.7
    max_tokens: int = 2048

@app.post("/gpu/inference")
def gpu_inference(req: GpuInferenceRequest, cap: Capability = Depends(authenticate)):
    check_permission(cap, "gpu.inference")

    import httpx
    ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    response = httpx.post(
        f"{ollama_url}/api/generate",
        json={
            "model": req.model,
            "prompt": req.prompt,
            "system": req.system,
            "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
            "stream": False,
        },
        timeout=120,
    )

    data = response.json()
    audit_log(cap.agent_id, "gpu.inference", {
        "model": req.model, "prompt_len": len(req.prompt)
    }, "OK")
    return {"response": data.get("response", ""), "model": req.model}

# ── MLX LoRA Inference & Fusion ───────────────────────────────────────────────

_PYTHON = sys.executable  # Use the same Python that runs the bridge (venv with mlx-lm)

# The only model the app uses. A model can bring its own Python code, which some
# versions of mlx-lm run without asking, so agents may not name another one.
_MLX_MODEL = "mlx-community/Qwen2.5-7B-Instruct-4bit"


def _check_model(cap: Capability, action: str, model: str) -> None:
    if model != _MLX_MODEL:
        audit_log(cap.agent_id, action, {"model": model[:200]}, "BLOCKED")
        raise HTTPException(status_code=403, detail=f"Only the model {_MLX_MODEL} is allowed")


def _copy_files(source: Path, folder: Path) -> None:
    """Copy the files in ``source`` into ``folder`` without following a symlink.

    Copied, not moved, because ``folder`` may be on another disk. A link in it
    with the name of a file is replaced, never written through. Raises OSError
    if ``folder`` itself has become a link.
    """
    opened = _open_folder(folder, create=True)
    try:
        for file in source.iterdir():
            with contextlib.suppress(FileNotFoundError):
                os.unlink(file.name, dir_fd=opened)
            # O_EXCL: only a new file, so never one that a link points to.
            copy = os.open(file.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=opened)
            with file.open("rb") as reader, os.fdopen(copy, "wb") as writer:
                shutil.copyfileobj(reader, writer)
    finally:
        os.close(opened)


class MlxGenerateRequest(BaseModel):
    model: str = _MLX_MODEL
    adapter_path: str = ""  # Empty = base model only
    prompt: str
    system: str = ""
    max_tokens: int = 512
    temperature: float = 0.7
    seed: int = 42

@app.post("/mlx/generate")
def mlx_generate(req: MlxGenerateRequest, cap: Capability = Depends(authenticate)):
    """Generate text using MLX with optional LoRA adapter."""
    check_permission(cap, "mlx.generate")
    _check_model(cap, "mlx.generate", req.model)

    adapter = check_path(cap, req.adapter_path) if req.adapter_path else None
    cmd = [
        _PYTHON, "-m", "mlx_lm", "generate",
        "--model", req.model,
        "--max-tokens", str(req.max_tokens),
        "--temp", str(req.temperature),
        "--seed", str(req.seed),
        "--prompt", req.prompt,
    ]
    try:
        with (_pinned(adapter) if adapter else contextlib.nullcontext()) as folder:
            result = subprocess.run(
                cmd + (["--adapter-path", str(folder)] if folder else []),
                capture_output=True, text=True, timeout=120,
            )
        if result.returncode != 0:
            audit_log(cap.agent_id, "mlx.generate", {
                "model": req.model, "error": result.stderr[:200]
            }, "FAILED")
            raise HTTPException(status_code=500, detail=f"MLX generation failed: {result.stderr[:300]}")

        # MLX output format: ==========\n<generated text>\n==========\n<stats>
        # Extract the text between the two ========== delimiters
        output = result.stdout.strip()
        parts = output.split("==========")
        if len(parts) >= 3:
            response_text = parts[1].strip()  # Text between first and second delimiter
        elif len(parts) == 2:
            response_text = parts[1].strip()
        else:
            response_text = output

        audit_log(cap.agent_id, "mlx.generate", {
            "model": req.model, "adapter": bool(req.adapter_path),
            "prompt_len": len(req.prompt), "response_len": len(response_text)
        }, "OK")
        return {
            "response": response_text,
            "model": req.model,
            "adapter": req.adapter_path or None,
        }
    except subprocess.TimeoutExpired:
        audit_log(cap.agent_id, "mlx.generate", {"model": req.model}, "TIMEOUT")
        raise HTTPException(status_code=408, detail="MLX generation timed out (120s)")
    except FileNotFoundError:
        raise HTTPException(status_code=501, detail="MLX not installed on host (pip install mlx-lm)")


class MlxFuseRequest(BaseModel):
    model: str = _MLX_MODEL
    adapter_path: str
    output_path: str

@app.post("/mlx/fuse")
def mlx_fuse(req: MlxFuseRequest, cap: Capability = Depends(authenticate)):
    """Fuse a LoRA adapter into a base model for faster inference."""
    check_permission(cap, "mlx.fuse")
    check_risk_tier(cap, "high")
    _check_model(cap, "mlx.fuse", req.model)
    adapter = check_path(cap, req.adapter_path)
    output = check_path(cap, req.output_path)
    # The tool also copies the model's own Python files into this folder, under
    # any name, so app/ is out as a whole: a protected file could be among them.
    app_folder = str(REPO_ROOT / "app").casefold()
    if _is_off_limits(output / "model.py") or app_folder in (
        str(folder).casefold() for folder in (output, *output.parents)
    ):
        audit_log(cap.agent_id, "mlx.fuse", {"output": req.output_path}, "BLOCKED")
        raise HTTPException(status_code=403, detail="Models may not be saved in this folder")

    # The tool writes through links, so it gets a folder that agents cannot reach.
    with tempfile.TemporaryDirectory(prefix="mlx-fuse-") as private:
        cmd = [
            _PYTHON, "-m", "mlx_lm", "fuse",
            "--model", req.model,
            "--save-path", private,
        ]
        try:
            with _pinned(adapter) as folder:
                result = subprocess.run(
                    [*cmd, "--adapter-path", str(folder)],
                    capture_output=True, text=True, timeout=300,
                )
        except subprocess.TimeoutExpired:
            audit_log(cap.agent_id, "mlx.fuse", {"model": req.model}, "TIMEOUT")
            raise HTTPException(status_code=408, detail="MLX fusion timed out (300s)")
        except FileNotFoundError:
            raise HTTPException(status_code=501, detail="MLX not installed on host (pip install mlx-lm)")
        if result.returncode != 0:
            audit_log(cap.agent_id, "mlx.fuse", {
                "model": req.model, "error": result.stderr[:200]
            }, "FAILED")
            raise HTTPException(status_code=500, detail=f"MLX fusion failed: {result.stderr[:300]}")
        try:
            _copy_files(Path(private), output)
        except OSError as e:
            audit_log(cap.agent_id, "mlx.fuse", {"output": req.output_path}, f"ERROR: {e}")
            raise HTTPException(status_code=500, detail=f"Model could not be saved: {e.strerror}")

    audit_log(cap.agent_id, "mlx.fuse", {
        "model": req.model, "adapter": req.adapter_path, "output": req.output_path
    }, "OK")
    return {
        "status": "fused",
        "model": req.model,
        "output_path": req.output_path,
    }


# ── Approval webhook (for Signal responses) ───────────────────────────────────

class ApprovalResponse(BaseModel):
    approval_id: str
    approved: bool
    sender: str

@app.post("/approval/respond")
def approval_respond(req: ApprovalResponse, x_approval_secret: str = Header(default="")):
    """Called by the Signal forwarder when a "<id> yes/no" message arrives.

    Counts only with the secret kept on this Mac, and only for a message sent
    from the owner's own number.
    """
    expected = approval_secret()
    if not expected or not hmac.compare_digest(
        x_approval_secret.encode(), expected.encode()
    ):
        audit_log("unknown", "approval.respond", {}, "DENIED")
        raise HTTPException(status_code=403, detail="Not allowed")
    owner = os.getenv("SIGNAL_OWNER_NUMBER", "").strip()
    if not owner or req.sender.strip() != owner:
        audit_log("unknown", "approval.respond", {"id": req.approval_id}, "NOT_OWNER")
        return {"status": "not_owner"}
    with _approval_lock:
        # "yes" and "no" have different ids, see _refusal_id.
        waiting = next((
            i for i in _pending_approvals
            if (i if req.approved else _refusal_id(i)) == req.approval_id
        ), None)
        if waiting is None:
            return {"status": "unknown_approval_id"}
        _pending_approvals[waiting] = req.approved
    audit_log("owner", "approval.respond", {"id": req.approval_id},
              "YES" if req.approved else "NO")
    return {"status": "recorded"}

# ── MLX status (public — no auth needed; reports availability only) ──────────

@app.get("/mlx/status")
def mlx_status():
    """MLX availability + currently-loaded model/adapter."""
    try:
        from host_bridge.mlx_routes import get_status
        return get_status()
    except Exception:
        # Fallback: quick import check
        try:
            import mlx_lm  # noqa: F401
            return {"available": True, "loaded_model": None, "loaded_adapter": None}
        except ImportError:
            return {"available": False}


# ── Health / Status ───────────────────────────────────────────────────────────

@app.get("/health")
def health():
    stopped = KILL_SWITCH_PATH.exists()
    return {
        "status": "killed" if stopped else "ok",
        "kill_switch": stopped,
        "capabilities_loaded": len(_capabilities),
        "pending_approvals": len([v for v in _pending_approvals.values() if v is None]),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

@app.get("/status")
def status(cap: Capability = Depends(authenticate)):
    check_permission(cap, "status")
    import platform
    return {
        "hostname": platform.node(),
        "os": platform.system(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "bridge_port": BRIDGE_PORT,
    }

# ── Run ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    # Containers still get here: Docker Desktop passes host.docker.internal on
    # to this address. Other computers on the network do not.
    uvicorn.run(app, host="127.0.0.1", port=BRIDGE_PORT)
