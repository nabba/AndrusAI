"""
bridge_client.py — Client for Host Bridge Service.

Used by agents inside the Docker container to access host resources
via the capability-gated bridge at host.docker.internal:9100.

Each agent gets a BridgeClient initialized with its capability token.
The client handles authentication, error responses, and provides
typed methods for each bridge endpoint.

IMMUTABLE — infrastructure-level module.
"""

import json
import logging
import os

logger = logging.getLogger(__name__)

BRIDGE_URL = "http://{}:{}".format(
    os.getenv("BRIDGE_HOST", "host.docker.internal"),
    os.getenv("BRIDGE_PORT", "9100"),
)

# How long the bridge waits for the owner to answer an approval request
# (APPROVAL_TIMEOUT_S in host_bridge/main.py).
OWNER_APPROVAL_WAIT_S = 300

class BridgeError(Exception):
    """Error from the host bridge."""
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code

class BridgeClient:
    """Client for the Host Bridge Service. Each agent gets one with its token."""

    def __init__(self, agent_id: str, token: str):
        self.agent_id = agent_id
        self.token = token
        self._base = BRIDGE_URL

    def _request(self, method: str, path: str, extra_wait: int = 0, **kwargs) -> dict:
        """Make a request to the bridge with capability token.

        HTTP timeout derives from the `timeout` field inside the JSON body
        if present (so slow osascript / mlx_generate jobs survive), otherwise
        defaults to 60s. Bridge itself caps per-action timeouts separately.
        ``extra_wait`` is added on top, for requests the owner may have to
        approve first; an unreachable bridge still fails within 60s.
        """
        import httpx
        # If the caller supplies a body timeout (common for /execute, /mlx/generate),
        # match httpx to body timeout + 30s grace so the request doesn't drop before
        # the subprocess finishes.
        body = kwargs.get("json") or {}
        http_timeout = max(60, int(body.get("timeout", 0)) + 30) if isinstance(body, dict) else 60
        try:
            response = httpx.request(
                method, f"{self._base}{path}",
                headers={"X-Capability-Token": self.token},
                timeout=httpx.Timeout(http_timeout + extra_wait, connect=60),
                **kwargs,
            )
            if response.status_code == 403:
                detail = response.json().get("detail", "Permission denied")
                logger.warning(f"bridge_client: {self.agent_id} denied for {path}: {detail}")
                return {"error": "permission_denied", "detail": detail}
            if response.status_code == 429:
                return {"error": "rate_limited", "detail": "Too many requests"}
            if response.status_code == 503:
                return {"error": "kill_switch", "detail": "System halted by operator"}
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.debug(f"bridge_client: request to {path} failed: {e}")
            return {"error": "connection_error", "detail": str(e)[:200]}

    # ── Filesystem ────────────────────────────────────────────────

    def read_file(self, path: str, max_bytes: int = 1_000_000) -> dict:
        return self._request("POST", "/filesystem/read", json={
            "path": path, "max_bytes": max_bytes,
        })

    def write_file(self, path: str, content: str, create_dirs: bool = False) -> dict:
        return self._request("POST", "/filesystem/write", json={
            "path": path, "content": content, "create_dirs": create_dirs,
        })

    def list_files(self, path: str, pattern: str = "*", recursive: bool = False) -> dict:
        return self._request("POST", "/filesystem/list", json={
            "path": path, "pattern": pattern, "recursive": recursive,
        })

    # ── Network ───────────────────────────────────────────────────

    def http_request(self, url: str, method: str = "GET",
                     headers: dict = None, body: str = None) -> dict:
        return self._request("POST", "/network/http", json={
            "method": method, "url": url,
            "headers": headers or {}, "body": body,
        })

    def scan_network(self, subnet: str = "192.168.1.0/24",
                     ports: list[int] = None) -> dict:
        return self._request("POST", "/network/scan", json={
            "subnet": subnet, "ports": ports or [80, 443, 8080, 22],
        })

    # ── Execution ─────────────────────────────────────────────────

    def execute(self, command: list[str], working_dir: str = "/tmp",
                timeout: int = 30, env: dict = None) -> dict:
        """Run a command on the Mac.

        Commands not listed in host_bridge/command_policy.py wait up to five
        minutes for the owner's yes on Signal; without it the result is
        ``{"error": "permission_denied", ...}``. The bridge refuses ``env``.

        A command that did not run has ``returncode`` -1, because callers read a
        missing code as success.
        """
        result = self._request("POST", "/execute", extra_wait=OWNER_APPROVAL_WAIT_S, json={
            "command": command, "working_dir": working_dir,
            "timeout": timeout, "env": env or {},
        })
        if "error" in result:
            result.setdefault("returncode", -1)
        return result

    # ── GPU / Ollama ──────────────────────────────────────────────

    def inference(self, prompt: str, model: str = "qwen3.5:35b-a3b-q4_K_M",
                  system: str = "", temperature: float = 0.7) -> dict:
        return self._request("POST", "/gpu/inference", json={
            "model": model, "prompt": prompt,
            "system": system, "temperature": temperature,
        })

    # ── MLX LoRA Training ─────────────────────────────────────────

    def mlx_generate(self, prompt: str,
                     model: str = "mlx-community/Qwen2.5-7B-Instruct-4bit",
                     adapter_path: str = "", system: str = "",
                     max_tokens: int = 512, temperature: float = 0.7,
                     seed: int = 42) -> dict:
        """Generate text via MLX on host, optionally with a LoRA adapter."""
        return self._request("POST", "/mlx/generate", json={
            "model": model, "adapter_path": adapter_path,
            "prompt": prompt, "system": system,
            "max_tokens": max_tokens, "temperature": temperature,
            "seed": seed,
        })

    def mlx_fuse(self, adapter_path: str, output_path: str,
                 model: str = "mlx-community/Qwen2.5-7B-Instruct-4bit") -> dict:
        """Fuse a LoRA adapter into the base model for faster inference."""
        return self._request("POST", "/mlx/fuse", json={
            "model": model, "adapter_path": adapter_path,
            "output_path": output_path,
        })

    def mlx_status(self) -> dict:
        """Query MLX availability on the host."""
        return self._request("GET", "/mlx/status")

    # ── Status ────────────────────────────────────────────────────

    def health(self) -> dict:
        return self._request("GET", "/health")

    def status(self) -> dict:
        return self._request("GET", "/status")

    # ── Convenience ───────────────────────────────────────────────

    def is_available(self) -> bool:
        """Check if the bridge is reachable."""
        try:
            result = self.health()
            return result.get("status") == "ok"
        except Exception:
            return False

# ── Agent token loading ───────────────────────────────────────────────────────
# SECURITY: Each agent reads ONLY its own token from a per-agent env var.
# This prevents privilege escalation where one agent reads another's token.
# Pattern: BRIDGE_TOKEN_{AGENT_ID_UPPER} → per-agent isolation

def _get_agent_token(agent_id: str) -> str | None:
    """Get capability token for a specific agent from per-agent env var.

    Reads BRIDGE_TOKEN_{AGENT_ID} (e.g., BRIDGE_TOKEN_COMMANDER).
    Falls back to AGENT_TOKENS JSON for backward compatibility, but
    only returns the requesting agent's own token — never exposes others.
    """
    # Primary: per-agent env var (most secure — no cross-agent exposure)
    env_key = f"BRIDGE_TOKEN_{agent_id.upper()}"
    token = os.getenv(env_key)
    if token:
        return token

    # Fallback: legacy AGENT_TOKENS JSON — extract ONLY this agent's token
    raw = os.getenv("AGENT_TOKENS", "")
    if raw:
        try:
            all_tokens = json.loads(raw)
            return all_tokens.get(agent_id)
        except (json.JSONDecodeError, AttributeError):
            pass

    return None

def get_bridge(agent_id: str) -> BridgeClient | None:
    """Get a BridgeClient for an agent. Returns None if no token configured."""
    token = _get_agent_token(agent_id)
    if not token:
        return None
    return BridgeClient(agent_id=agent_id, token=token)
