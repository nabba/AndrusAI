from crewai.tools import tool
import docker
import logging
from app.config import get_settings
from app.forge.runtime.python_sandbox import pack_code

logger = logging.getLogger(__name__)
settings = get_settings()


@tool("execute_code")
def execute_code(language: str, code: str) -> str:
    """
    Execute code safely inside a Docker sandbox.
    language: 'python', 'bash', 'node', or 'ruby'
    code: the source code to execute
    Returns stdout + stderr, max 4000 chars.
    """
    # Normalize to lowercase so "Python" / "PYTHON" are accepted
    language = language.lower().strip()

    # cmd is a list so it can include flags without shell interpretation risks
    ALLOWED_LANGUAGES: dict[str, list[str]] = {
        "python": ["python3"],
        "bash":   ["bash"],
        # --max-old-space-size caps V8 heap to prevent OOM abuse
        "node":   ["node", "--max-old-space-size=256"],
        "ruby":   ["ruby"],
    }

    interpreter = ALLOWED_LANGUAGES.get(language)
    if interpreter is None:
        return f"Unsupported language: {language!r}. Allowed: {', '.join(ALLOWED_LANGUAGES)}"

    # The code travels inside the request that starts the container
    MAX_CODE_BYTES = 512_000  # 512 KB
    if len(code.encode()) > MAX_CODE_BYTES:
        return f"Code too large (max {MAX_CODE_BYTES // 1024} KB)."

    command, environment = pack_code(interpreter, code)
    # HTTP socket timeout for the Docker daemon API. Must cover the
    # longest sandbox run we permit plus buffer for log+remove calls
    # made after container.wait() returns.
    #
    # PR 1 fix (2026-05-16): previously this was hard-coded to 10s and
    # the ``containers.run()`` call below passed
    # ``timeout=settings.sandbox_timeout_seconds`` as a kwarg — but the
    # Docker SDK does not accept a ``timeout`` kwarg on ``run()``, so it
    # was silently ignored. The effective wall-clock cap was the 10s
    # HTTP timeout, not the documented ``sandbox_timeout_seconds``
    # (default 30s). Wall-clock enforcement now happens via
    # ``detach=True`` + ``container.wait()`` + ``container.kill()`` on
    # timeout, which guarantees the container is actually terminated.
    client = docker.from_env(timeout=settings.sandbox_timeout_seconds + 10)

    container = None
    output = ""
    try:
        container = client.containers.run(
            settings.sandbox_image,
            command=command,  # List form avoids shell injection
            environment=environment,  # The code; no Mac folder is mounted
            network_disabled=True,  # No network in sandbox
            read_only=True,  # No writing to container FS
            mem_limit=settings.sandbox_memory_limit,
            nano_cpus=int(settings.sandbox_cpu_limit * 1e9),
            cap_drop=["ALL"],  # Drop all Linux capabilities
            security_opt=["no-new-privileges:true"],
            detach=True,  # Required for wait+kill timeout enforcement
        )
        try:
            wait_result = container.wait(
                timeout=settings.sandbox_timeout_seconds,
            )
            # Container exited within the wall-clock cap — fetch logs
            logs = container.logs(stdout=True, stderr=True)
            output = logs.decode("utf-8", errors="replace")
            status = (
                wait_result.get("StatusCode", 0)
                if isinstance(wait_result, dict) else 0
            )
            if status != 0 and not output:
                output = f"Runtime error: container exited with status {status}"
        except Exception as wait_exc:
            # Most common case: the underlying HTTP wait timed out
            # because the container is still running past our
            # wall-clock cap. Kill it explicitly so it doesn't linger
            # on the host after this call returns.
            logger.info(
                "code_executor: sandbox wait failed (%s) — killing container",
                type(wait_exc).__name__,
            )
            try:
                container.kill()
            except Exception:
                pass
            output = (
                f"Execution error: sandbox exceeded "
                f"{settings.sandbox_timeout_seconds}s wall-clock limit"
            )
    except docker.errors.ContainerError as e:
        output = f"Runtime error:\n{e.stderr.decode('utf-8', errors='replace')}"
    except Exception as exc:
        # Surface the actual exception so agents (and diagnostics) see WHY
        # sandboxing failed — not the previous opaque fallback message.
        # Common causes: image not present, the Docker filter refusing the
        # request (app/docker_broker/policy.py), CPU/memory over-commit.
        logger.exception("code_executor: sandbox run failed — %s: %s",
                         type(exc).__name__, exc)
        output = (
            f"Execution error: sandbox failed to run "
            f"({type(exc).__name__}: {str(exc)[:300]})"
        )
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass

    return output[:4000]


# ── Tool registry annotation (Phase 1a, passive) ────────────────────
try:
    from app.tool_registry import Lifecycle, Tier, register_tool

    @register_tool(
        name="execute_code",
        capabilities=["executes-code"],
        description=(
            "Run Python code in the in-process sandbox. 512m RAM, 0.5 "
            "CPU, 30s wall-clock, no network. Use this BEFORE "
            "delivering code to the user — never deliver code you "
            "haven't executed. Returns stdout/stderr (truncated to "
            "4000 chars). Common languages: python, bash."
        ),
        tier=Tier.PRODUCTION,
        lifecycle=Lifecycle.SINGLETON,
    )
    def _execute_code_registry_factory():
        return execute_code
except ImportError:
    pass
