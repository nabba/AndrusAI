"""
subia.hooks — integration surface for the CIL loop into the
crewai-amendments lifecycle hook system.

Built in Phase 4 alongside the CIL loop. Not yet wired into the live
orchestrator — that happens in a separate plug-in step once this
surface is reviewed. See PROGRAM.md Phase 4.

The hook surface is intentionally minimal:

  class SubIALifecycleHooks:
      pre_task(agent, task) -> injection_context:str
      post_task(agent, task, result) -> None

  register(hooks_registry, subia_hooks) -> None
  unregister(hooks_registry, subia_hooks) -> None

`hooks_registry` is duck-typed — any object with .register(name,
when, fn, priority=…) and .unregister(name) methods works. In
production it will be the existing `app.lifecycle_hooks` registry.
In tests it can be a dict-backed mock.

Operation classification:
  - Task descriptions containing "ingest", "new source" → "ingest"
  - Task containing "lint", "health check"               → "lint"
  - Task containing "wiki_read" or "read"                → "wiki_read"
  - Otherwise                                            → "task_execute"

All classified operations are fed to SubIALoop which then decides
full vs compressed via SUBIA_CONFIG.

Context injection: pre_task returns a structured SubIA context block
as a string that the caller appends to the agent's task context.
Format matches SubIA Part I §4.2 — a bordered block that the agent
reads but cannot modify.

Infrastructure-level. Not agent-modifiable.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable

from app.project_context import project_scope
from app.subia.config import SUBIA_CONFIG
from app.subia.kernel import SubjectivityKernel
from app.subia.loop import CILResult, SubIALoop
from app.subia.memory.episode_store import current_project

logger = logging.getLogger(__name__)


_HOOK_NAME_PRE = "subia_pre_task"
_HOOK_NAME_POST = "subia_post_task"

# Low priority so safety and budget hooks still run first.
_HOOK_PRIORITY = 20


# ── Task outcomes ─────────────────────────────────────────────────

# Openings of the replies app/main.py, the Commander and the crews send when
# something failed. They return them like any answer, so the text is the only
# evidence of these failures. Lower case, "-" for any dash, no leading symbols.
# tests/test_subia_wiring_repair.py fails when a sender rewords one.
SYSTEM_FAILURE_REPLIES: tuple[str, ...] = (
    "sorry - your request ran for 10+ minutes",
    "sorry - your request ran for 20+ minutes",
    "sorry - the task stopped after hitting the",
    "sorry - the task stopped producing partial results",
    "sorry - your request stalled",
    "sorry - your request hit the absolute 45-minute ceiling",
    "sorry - i wasn't able to put together an answer",
    "sorry, an error occurred processing your request",
    "sorry, an internal error occurred",
    "sorry, i had trouble understanding that request",
    "sorry, i couldn't produce a response",
    "something went wrong processing your request",
    "vabandust, mu vastus ei \u00f5nnestunud",
    "router llm is currently unavailable",
    "artifact verification failed]",
    "ingestion error:",
    "no attachments could be processed",
    "blocked by safety/budget hook",
    "dangerous operation blocked: '",
    "research failed: no sub-agents returned results",
    "dossier build failed: ",
    "tech radar failed: ",
    "retrospective analysis failed: ",
)
# The same, for replies that name a crew or a provider.
_NAMED_FAILURE_RE = re.compile(
    r"the [^.\n]{1,60} step didn't produce an answer:"
    r"|today's [^.\n]{1,60} budget is exhausted"
    r"|crew [\w-]{1,40} failed:"
    r"|budget exceeded( for \S{1,60} in \d{4}-\d\d)?\s*$"
    r"|constitutional violation: '[^'\n]{1,80}' detected in action",
    re.IGNORECASE,
)
_ERROR_OUTPUT_RE = re.compile(r"(error|exception|traceback)\s*[:(]", re.IGNORECASE)
_REFUSAL_RE = re.compile(
    r"i (cannot|can't|could not|couldn't|am unable to|was unable to)\b"
    r"|i'm (withholding the draft|pausing on this recommendation)\b"
    r"|i tried to answer your request but couldn't\b",
    re.IGNORECASE,
)
_PLAIN_PUNCTUATION = str.maketrans({"\u2014": "-", "\u2013": "-", "\u2019": "'"})


@dataclass(frozen=True)
class TaskOutcome:
    """What is known about a finished task. ``success=None`` means unknown."""
    success: bool | None
    reason: str


def resolve_outcome(
    reported: object, text: str | None = None, error: str = "",
) -> TaskOutcome:
    """Decide how a task ended from evidence; never assume success.

    Args:
        reported: the caller's own verdict; anything but True/False is unknown.
        text:     the reply, or None when the caller supplied none.
        error:    the error the caller attached, if any.

    A refusal counts as unknown rather than failure, so that declining
    honestly is not punished.
    """
    if error or reported is False:
        return TaskOutcome(False, "reported failure")
    if text is not None:
        opening = text.strip().translate(_PLAIN_PUNCTUATION)
        if not opening:
            return TaskOutcome(False, "empty reply")
        opening = opening.lstrip("\u26a0\ufe0f [")
        if (opening.lower().startswith(SYSTEM_FAILURE_REPLIES)
                or _NAMED_FAILURE_RE.match(opening)):
            return TaskOutcome(False, "system failure reply")
        if _REFUSAL_RE.match(opening):
            return TaskOutcome(None, "declined")
        if reported is not True and _ERROR_OUTPUT_RE.match(opening):
            return TaskOutcome(False, "error output")
    if reported is True:
        return TaskOutcome(True, "reported success")
    return TaskOutcome(None, "no result reported")


class SubIALifecycleHooks:
    """Lifecycle hooks that run the CIL loop around every agent task.

    Args:
        loop:  A SubIALoop instance with its dependencies already wired.
               The hooks do NOT construct gates or predictors — those
               are the caller's responsibility, keeping the surface
               testable and swappable.
    """

    def __init__(self, loop: SubIALoop) -> None:
        self.loop = loop
        # One live loop/kernel is shared by the Commander's worker pool.
        # SubIALoop carries transient attentional state, so each half-cycle
        # must be atomic when specialist crews execute concurrently.
        self._lock = threading.RLock()
        # Remember the pre_task result so post_task can align context.
        self._last_pre: dict[str, CILResult] = {}

    # ── pre_task ──────────────────────────────────────────────────

    def pre_task(self, agent: Any, task: Any) -> str:
        """Called before every agent task execution.

        Returns a string: the SubIA context block to prepend to the
        agent's existing context. Never raises — all failures are
        contained inside the CIL loop itself.
        """
        agent_role = getattr(agent, "role", "unknown")
        description = self._get_description(task)
        explicit = getattr(task, "operation_type", None)
        operation_type = (
            str(explicit) if isinstance(explicit, str) and explicit
            else self._classify_operation(description)
        )

        project = current_project()
        # The lock can take a while, and the user may switch meanwhile. An
        # unknown project ("") stays unknown too.
        with self._lock, project_scope(project):
            result = self.loop.pre_task(
                agent_role=agent_role,
                task_description=description,
                operation_type=operation_type,
            )
            result.project = project

            task_id = getattr(task, "id", None) or id(task)
            self._last_pre[str(task_id)] = result
            # A caller that aborts after PRE_TASK may never emit ON_COMPLETE.
            # Bound this diagnostic cache so contained failures cannot become
            # a process-lifetime memory leak.
            while len(self._last_pre) > 512:
                self._last_pre.pop(next(iter(self._last_pre)))

        return self._build_injection(result)

    # ── post_task ─────────────────────────────────────────────────

    def post_task(self, agent: Any, task: Any, task_result: Any) -> None:
        """Called after every agent task execution."""
        agent_role = getattr(agent, "role", "unknown")
        description = self._get_description(task)
        explicit = getattr(task, "operation_type", None)
        operation_type = (
            str(explicit) if isinstance(explicit, str) and explicit
            else self._classify_operation(description)
        )

        # Normalize task_result into a dict the loop expects.
        result_dict: dict
        if isinstance(task_result, dict):
            result_dict = dict(task_result)
        else:
            result_dict = {"result": str(task_result)}
        reply = result_dict.get("result")
        if reply is None:
            # Only a status was given: a blank summary is not a blank reply.
            actual_content = str(task_result)[:500]
            text = str(result_dict.get("summary") or "") or None
        else:
            text = str(reply)
            actual_content = text[:500]
            result_dict.setdefault("summary", text[:200])

        outcome = resolve_outcome(
            result_dict.get("success"), text,
            str(result_dict.get("error") or ""),
        )
        result_dict["success"] = outcome.success
        result_dict["outcome_reason"] = outcome.reason

        task_id = str(getattr(task, "id", None) or id(task))
        with self._lock:
            pre = self._last_pre.get(task_id)
            # The user can have switched to another project since it started.
            result_dict["project"] = pre.project if pre is not None else ""
            predicted = pre.step("5_predict") if pre is not None else None
            try:
                self.loop.post_task(
                    agent_role=agent_role,
                    task_description=description,
                    operation_type=operation_type,
                    task_result=result_dict,
                    actual_content=actual_content,
                    prediction_id=str(
                        predicted.details.get("prediction_id", "")
                        if predicted is not None else ""
                    ),
                    episode_items=pre.episode_items if pre is not None else [],
                )
            finally:
                # Clean up pre_task cache to bound memory.
                self._last_pre.pop(task_id, None)

    # ── Helpers ───────────────────────────────────────────────────

    def _get_description(self, task: Any) -> str:
        """Extract a task description string from whatever shape
        the caller handed us.
        """
        for attr in ("description", "prompt", "input", "name"):
            value = getattr(task, attr, None)
            if isinstance(value, str):
                return value
        if isinstance(task, str):
            return task
        return str(task)[:200]

    def _classify_operation(self, description: str) -> str:
        """Heuristic classification from SubIA Part I §4.2.

        The caller may also pass a task object with an explicit
        `operation_type` attribute — we honour that if present, so the
        crew-lifecycle stub (which knows it's a `crew_kickoff`) doesn't
        need to encode that into free-form text.
        """
        lower = description.lower()
        if "crew_kickoff" in lower:
            return "crew_kickoff"
        if "ingest" in lower or "new source" in lower:
            return "ingest"
        if "lint" in lower or "health check" in lower:
            return "lint"
        if "wiki_read" in lower or "wiki read" in lower:
            return "wiki_read"
        if "wiki_search" in lower or "wiki search" in lower:
            return "wiki_search"
        if "routine" in lower:
            return "routine_query"
        return "task_execute"

    def _build_injection(self, result: CILResult) -> str:
        """Format the CIL pre_task result as a context-block string.

        The agent sees this as additional context, not as a tool
        call or parameter. It cannot modify the block.
        """
        ctx = result.context_for_agent
        lines = ["", "--- SubIA Context ---", f"loop: {result.loop_type}"]

        scene = ctx.get("scene_summary") or []
        if scene:
            lines.append(f"scene ({len(scene)} items):")
            for entry in scene[:5]:
                summary = entry.get("summary", "")   # cut by the loop
                salience = entry.get("salience", 0.0)
                lines.append(f"  - [{salience:.2f}] {summary}")

        if "homeostatic_deviations" in ctx:
            dev = ctx["homeostatic_deviations"]
            parts = [f"{k}={v:+.2f}" for k, v in dev.items()]
            lines.append(f"homeostatic-alerts: {', '.join(parts)}")

        pred = ctx.get("prediction")
        if pred:
            lines.append(
                f"prediction: conf={pred.get('confidence', 0.5):.2f}"
            )

        cascade = ctx.get("cascade_recommendation", "maintain")
        if cascade != "maintain":
            lines.append(f"cascade: {cascade}")

        dispatch = ctx.get("dispatch")
        if dispatch and dispatch.get("verdict") != "ALLOW":
            lines.append(
                f"dispatch: {dispatch['verdict']} — "
                f"{dispatch.get('reason', '')[:120]}"
            )

        lines.append("--- End SubIA Context ---")
        lines.append("")
        return "\n".join(lines)


# ── Registration helpers ──────────────────────────────────────────

def register(
    hooks_registry: Any,
    subia_hooks: SubIALifecycleHooks,
    priority: int = _HOOK_PRIORITY,
) -> None:
    """Register subia_hooks with a duck-typed registry.

    The registry must expose a register(name, when, fn, priority=...)
    method. Registration is idempotent: a second call with the same
    name replaces the first.
    """
    _idempotent_register(hooks_registry, _HOOK_NAME_PRE, "pre_task",
                         subia_hooks.pre_task, priority)
    _idempotent_register(hooks_registry, _HOOK_NAME_POST, "post_task",
                         subia_hooks.post_task, priority)


def unregister(hooks_registry: Any) -> None:
    """Remove the SubIA hooks from a registry, if registered."""
    for name in (_HOOK_NAME_PRE, _HOOK_NAME_POST):
        unreg = getattr(hooks_registry, "unregister", None)
        if callable(unreg):
            try:
                unreg(name)
            except Exception:
                logger.debug("hooks unregister failed for %s", name,
                             exc_info=True)


def _idempotent_register(
    registry: Any, name: str, when: str,
    fn: Callable, priority: int,
) -> None:
    unreg = getattr(registry, "unregister", None)
    if callable(unreg):
        try:
            unreg(name)
        except Exception:
            pass
    reg = getattr(registry, "register", None)
    if callable(reg):
        try:
            reg(name, when, fn, priority=priority)
        except TypeError:
            # Registry that does not accept the priority kwarg —
            # try without it.
            reg(name, when, fn)
    else:
        raise TypeError(
            f"hooks registry {type(registry).__name__} has no register(...)"
        )
