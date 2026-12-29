"""Grounding ↔ Chat-handler bridge (Phase 15).

Two thin wrappers the existing chat handler can call. Both are
defensive — if grounding is disabled or fails, the chat path keeps
working. When the check of an answer fails, the answer says so. When a
correction was not saved, the reply to it says so, and why.

Wire-in (single-line addition at each touch-point):

    # In the chat handler, just before sending the response:
    from app.subia.connections.grounding_chat_bridge import ground_response
    response = ground_response(response, user_message=user_text)

    # In the chat handler, when receiving a new user message:
    from app.subia.connections.grounding_chat_bridge import observe_user_correction
    observe_user_correction(user_text, prior_response=last_bot_response)

That's it — no other changes required: both have to be called in the task
that handles the message, as a notice is passed on inside of it. Activation: set
SUBIA_GROUNDING_ENABLED=1 in the environment.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Optional

from app.subia.grounding import GroundingPipeline, GroundingResult, DetectedCorrection
from app.subia.grounding.pipeline import unchecked
from app.subia.grounding.rewriter import not_saved_notice

logger = logging.getLogger(__name__)


# Process-local singleton — built lazily on first use.
_pipeline: Optional[GroundingPipeline] = None

# A message whose correction was not saved, and what the reply to it says about
# that. Every message is handled in a task of its own, which sees only what was
# set in it: this cannot get into the reply to another one.
_notice: ContextVar[tuple[str, str]] = ContextVar("grounding_notice", default=("", ""))


def get_pipeline() -> GroundingPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = GroundingPipeline()
    return _pipeline


def reset_pipeline_for_tests(pipeline: Optional[GroundingPipeline] = None) -> None:
    """Test helper — never call from production code."""
    global _pipeline
    _pipeline = pipeline


def ground_response(
    draft: str,
    *,
    user_message: str = "",
) -> str:
    """Pre-egress hook. Returns the rewritten response (or draft if
    grounding is disabled / errors), after what the user has to be told
    about their correction or a failed check.

    Use in the chat handler as a transparent transformer:
        response = ground_response(response, user_message=user_text)
    """
    if draft is None:
        return draft
    corrected, notice = _notice.get()
    _notice.set(("", ""))
    if corrected not in user_message:
        notice = ""
    try:
        result: GroundingResult = get_pipeline().check_egress(
            draft, user_message=user_message,
        )
        return notice + result.text
    except Exception as exc:
        logger.warning(
            "grounding bridge: ground_response failed; passing draft "
            "through unchecked: %s", exc,
        )
        return notice + unchecked(draft)


def observe_user_correction(
    user_message: str,
    *,
    prior_response: str = "",
    loop_count: int = 0,
) -> Optional[DetectedCorrection]:
    """Post-ingress hook. Detects + synchronously persists corrections.

    Returns the DetectedCorrection if one was captured, else None.
    Never raises.
    """
    _notice.set(("", ""))
    if not user_message:
        return None
    try:
        correction = get_pipeline().observe_user_message(
            user_message,
            prior_response=prior_response,
            loop_count=loop_count,
        )
        if correction and correction.not_saved:
            _notice.set((user_message, not_saved_notice(
                correction.normalized_value, correction.not_saved)))
        return correction
    except Exception as exc:
        logger.warning(
            "grounding bridge: observe_user_correction failed: %s", exc,
        )
        return None


def is_grounding_enabled() -> bool:
    """Surface the feature-flag state for diagnostic endpoints."""
    return bool(get_pipeline().config.enabled)
