"""Python sandbox runtime — pure compute, no I/O (Phase 2 limitation).

Reuses the existing code_executor's Docker pattern: network disabled, RO
filesystem, mem/CPU caps, all caps dropped. The forged tool's source is
wrapped in a small harness that:

  1. Holds the input parameters as JSON
  2. Calls the tool's ``run(**params)`` function
  3. Prints the JSON-serialised result to stdout

A future phase will add a capability-mediated I/O bridge (the tool would call
``forge.http_get(url)`` which RPCs to the gateway, runs through the HTTP
guard, returns the response). For now: pure compute. Tools that need network
access should be declarative.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

from app.config import get_settings
from app.forge.manifest import ToolManifest

logger = logging.getLogger(__name__)


_HARNESS_TEMPLATE = '''# Forge sandbox harness — auto-prepended.
import json, sys, traceback

_PARAMS = json.loads({params_json!r})
{user_source}

if __name__ == "__main__":
    try:
        _result = run(**_PARAMS)
    except Exception as exc:
        print(json.dumps({{
            "_forge_error": f"{{type(exc).__name__}}: {{exc}}",
            "_forge_traceback": traceback.format_exc(),
        }}), flush=True)
        sys.exit(1)
    try:
        print(json.dumps({{"_forge_ok": True, "result": _result}}), flush=True)
    except (TypeError, ValueError) as exc:
        print(json.dumps({{
            "_forge_error": f"result not JSON-serialisable: {{exc}}",
        }}), flush=True)
        sys.exit(2)
'''


# The one folder that is writable in a read-only container; it exists only in
# memory. Node and Ruby need a file with a real path, so not /dev/fd.
_CODE_FILE = "/dev/shm/code"

# Runs inside the sandbox: puts the code from the environment into that file,
# then starts the interpreter on it.
_LOADER = """
import base64, os, sys
names = sorted(name for name in os.environ if name.startswith("SANDBOX_CODE_"))
code = base64.b64decode("".join(os.environ.pop(name) for name in names))
file, *interpreter = sys.argv[1:]
with open(file, "wb") as writer:
    writer.write(code)
os.execvp(interpreter[0], [*interpreter, file])
"""

# Linux refuses a single environment variable above 128 KB.
_CHUNK = 100_000


def pack_code(interpreter: list[str], code: str) -> tuple[list[str], dict[str, str]]:
    """Return the command and environment that run ``code`` in the sandbox image.

    The code travels inside the request that starts the container, because the
    Docker filter lets no container mount a folder of the Mac.
    """
    encoded = base64.b64encode(code.encode()).decode()
    chunks = [encoded[i:i + _CHUNK] for i in range(0, len(encoded), _CHUNK)]
    environment = {f"SANDBOX_CODE_{n:03}": chunk for n, chunk in enumerate(chunks)}
    return ["python3", "-c", _LOADER, _CODE_FILE, *interpreter], environment


def run_python_sandbox(
    manifest: ToolManifest,
    source_code: str,
    params: dict[str, Any],
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Execute a python_sandbox tool. Pure-compute only in this phase.

    Returns the same shape as run_declarative for symmetry:
      ok, result, error, elapsed_ms, capability_used (always None — no I/O),
      resolved_ip (None), status_code (None).
    """
    import docker

    settings = get_settings()
    timeout = timeout_seconds or settings.sandbox_timeout_seconds

    full_source = _HARNESS_TEMPLATE.format(
        params_json=json.dumps(params or {}), user_source=source_code,
    )
    if len(full_source.encode()) > 512_000:
        return {
            "ok": False,
            "result": None,
            "error": "source and parameters too large (max 512 KB)",
            "capability_used": None,
            "resolved_ip": None,
            "status_code": None,
            "elapsed_ms": 0,
        }

    command, environment = pack_code(["python3"], full_source)
    start = time.monotonic()
    container = None
    try:
        # Must outlast the wait below.
        client = docker.from_env(timeout=timeout + 10)
        container = client.containers.run(
            settings.sandbox_image,
            command=command,
            environment=environment,
            network_disabled=True,
            read_only=True,
            mem_limit=settings.sandbox_memory_limit,
            nano_cpus=int(settings.sandbox_cpu_limit * 1e9),
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            detach=True,  # Required to stop the container at the time limit
        )
        exit_code = container.wait(timeout=timeout)["StatusCode"]
        output_text = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning("forge.python_sandbox: container failed: %s", exc)
        return _shape_failure(
            f"sandbox failed or exceeded {timeout}s: {type(exc).__name__}: {exc}", start)
    finally:
        if container is not None:
            try:
                container.remove(force=True)  # Also stops it
            except Exception as exc:
                logger.warning("forge.python_sandbox: container not removed: %s", exc)

    elapsed_ms = int((time.monotonic() - start) * 1000)

    # Pull the last JSON line from stdout (harness emits exactly one).
    last_json: dict[str, Any] | None = None
    for line in reversed(output_text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            last_json = json.loads(line)
            break
        except json.JSONDecodeError:
            continue

    if last_json is None:
        return {
            "ok": False,
            "result": None,
            "error": f"no JSON output captured; raw: {output_text[:2000]}",
            "capability_used": None,
            "resolved_ip": None,
            "status_code": None,
            "elapsed_ms": elapsed_ms,
        }

    if last_json.get("_forge_error"):
        return {
            "ok": False,
            "result": None,
            "error": str(last_json["_forge_error"]),
            "capability_used": None,
            "resolved_ip": None,
            "status_code": None,
            "elapsed_ms": elapsed_ms,
            "traceback": last_json.get("_forge_traceback"),
        }

    # The JSON may be the tool's own output from before it stopped.
    if exit_code != 0:
        return _shape_failure(
            f"the tool stopped with exit code {exit_code}; raw: {output_text[:2000]}", start)

    return {
        "ok": True,
        "result": last_json.get("result"),
        "error": None,
        "capability_used": None,
        "resolved_ip": None,
        "status_code": None,
        "elapsed_ms": elapsed_ms,
    }


def _shape_failure(msg: str, start: float) -> dict[str, Any]:
    return {
        "ok": False,
        "result": None,
        "error": msg[:4000],
        "capability_used": None,
        "resolved_ip": None,
        "status_code": None,
        "elapsed_ms": int((time.monotonic() - start) * 1000),
    }
