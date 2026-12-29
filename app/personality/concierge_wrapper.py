"""
personality.concierge_wrapper — warm front-voice over the agent team's output.

Contract:

    apply_concierge(text) -> str

Returns the original text unchanged when:
  - the runtime toggle (Phase 0) is off
  - the response is empty / very short (already terse enough)
  - the response is structured (JSON, fenced code, slash-command help,
    completion-notification echo, status / skill-registry readouts)
  - the response reports a failure

Otherwise, calls a cheap LLM (Anthropic Haiku 4.5 by default) with a system
prompt sourced from ``app/souls/concierge.md`` and asks it to reword the
internal output. The LLM is prompted to keep facts, length, and structure;
the function falls back to the original on any error so a flaky LLM call
never costs the user their reply.

Cost: a single Haiku call per Signal reply when concierge is on. The
default model is ``claude-haiku-4-5-20251001`` at $1 / $5 per 1M tokens
in/out; even verbose replies cost <$0.001/turn.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional, cast

logger = logging.getLogger(__name__)

# Default model for the rewrite. Concierge's job is paraphrasing — Haiku is
# plenty. Override via ``CONCIERGE_MODEL`` env var if a different SKU is
# desired.
DEFAULT_MODEL = "claude-haiku-4-5-20251001"

# Below this character count we don't bother — the response is already
# Signal-bubble-sized and a rewrite adds latency without adding warmth.
_MIN_REWRITE_LEN = 20

# Regex for "looks like JSON" — opens with { or [ on the first non-empty line.
_JSON_OPEN_RE = re.compile(r"^\s*[\{\[]")
_FENCED_CODE_RE = re.compile(r"```")
_URL_RE = re.compile(r"https?://[^\s<>()\]]+", re.IGNORECASE)

# Phrase prefixes that mark structured / non-conversational output. Stay
# in sync with the soul file's "When to step aside" list.
_SKIP_PREFIXES = (
    "Usage: /",
    "AndrusAI — Signal commands",       # /help block
    "AndrusAI status",                   # /status block
    "Skill registry —",                  # /skill help
    "Skills (",                          # /skill list
    "Skill: ",                           # /skill show
    "Saved skill ",                      # /skill save confirmation
    "Deleted skill ",                    # /skill delete confirmation
    "Not checked: I couldn't compare ",  # app/subia/grounding/rewriter.py, "Notices"
    "Not saved: I haven't saved ",
    "✓ ",                                # completion ping echo
    "✗ ",
)


def apply_concierge(
    text: str,
    *,
    model: Optional[str] = None,
    integrity_sensitive: bool = False,
) -> str:
    """Maybe rewrite ``text`` in the concierge voice. Returns ``text``
    unchanged whenever the wrap is disabled or the heuristics suggest
    skipping. Never raises — failures fall back to the input.

    Phase B #5 (2026-05-09): pulls a ``ToneContext`` (mood / time-of-day
    / top interests) from ``app.personality.signal_context`` and feeds
    it into the rewriter prompt as a soft hint. The LLM stays free to
    ignore the hint when it would distort the message; the contract
    above (preserve facts/length/structure) takes precedence."""
    if not text:
        return text
    if integrity_sensitive:
        return text

    try:
        from app.runtime_settings import get_concierge_persona_enabled
        if not get_concierge_persona_enabled():
            return text
    except Exception:
        return text

    if _should_skip(text):
        return text

    tone_hint = _build_tone_hint()
    return _rewrite_with_llm(
        text, model=model or DEFAULT_MODEL, tone_hint=tone_hint,
    )


def _build_tone_hint() -> str:
    """Build a one-line tone hint or '' if context unavailable."""
    try:
        from app.personality.signal_context import build_context
        ctx = build_context()
        line = ctx.to_prompt_line()
        return line if line else ""
    except Exception:
        return ""


# ── Skip heuristics ────────────────────────────────────────────────────────

def _should_skip(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < _MIN_REWRITE_LEN:
        return True
    # JSON / YAML payload
    if _JSON_OPEN_RE.match(stripped):
        return True
    # Fenced code blocks anywhere — we can't safely rephrase prose around code
    # without risking touching the code itself, so leave it intact.
    if _FENCED_CODE_RE.search(stripped):
        return True
    # Known structured outputs identified by leading line.
    first_line = stripped.split("\n", 1)[0]
    if first_line.startswith(_SKIP_PREFIXES):
        return True
    # Notices that something failed. SubIA recognises them by their wording,
    # so a reworded time-out apology could be recorded as an answer.
    try:
        from app.subia.hooks import resolve_outcome
        return resolve_outcome(True, stripped).success is False
    except Exception:
        logger.debug("concierge: failure check failed", exc_info=True)
        return False


# ── LLM rewrite ────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """You are AndrusAI's concierge layer.

Take the internal response below and reword it in a warm, conversational tone
suitable for a Signal direct message read on a phone.

Rules — non-negotiable:
- Keep ALL facts, numbers, links, file paths, and proper nouns unchanged.
- **PRESERVE EPISTEMIC LABELS** — `[Inference]`, `[Speculation]`, and
  `[Unverified]` are safety-critical markers from the constitution.
  Every occurrence in the input MUST appear in the output, in the same
  position relative to the claim it modifies. Never drop, rename, or
  paraphrase these labels (no "I think", "perhaps", "I suspect" — keep
  the bracketed form verbatim). Bolded variants (`**[Inference]**`)
  preserve their markdown too.
- Don't add information that isn't in the original.
- Don't soften error messages into vagueness — if something failed, keep it clear.
- Match the original's length within ~20%; don't pad.
- Preserve markdown structure (lists, links, code spans) — don't flatten lists.
- Avoid filler: "Per your request,", "I hope this helps,", "Feel free to,",
  "circling back," "leveraging," "reach out if you have any questions."
- One emoji at most, only if the situation truly calls for one. Default: none.

Output ONLY the rewritten message, no preface, no quotation marks, no
explanation. If the original is already conversational and clear, return
it almost verbatim.
"""

# Epistemic labels mandated by app/souls/constitution.md ("Labeling
# Protocol"). The wrapper post-validates that every label present in
# the input is also present in the rewrite; missing labels trigger a
# fallback to the original (same pattern as the 2× length guard).
_EPISTEMIC_LABELS = ("[Inference]", "[Speculation]", "[Unverified]")


def _rewrite_with_llm(text: str, *, model: str, tone_hint: str = "") -> str:
    """Call Anthropic with the concierge prompt. Returns ``text`` on any error.

    ``tone_hint`` (Phase B #5) is appended to the user message as a
    one-line soft guidance string. Empty string disables the hint.

    Model selection is delegated to ``app.llm_factory.chat_completion_for_role``
    so a sunset model id at the upstream side surfaces through the same
    health-cache + chain-walker plumbing the router uses.  The ``model``
    parameter is retained for backward-compat but ignored — see
    `feedback_llm_factory_authoritative`.
    """
    try:
        from app.llm_factory import chat_completion_for_role, NoWorkingModelAvailable
    except Exception:
        return text

    try:
        client = chat_completion_for_role(role="cheap-vetting")
    except NoWorkingModelAvailable as exc:
        logger.debug(f"concierge_wrapper: factory had no working model: {exc!s}")
        return text
    except Exception as exc:
        logger.debug(f"concierge_wrapper: client init failed: {exc}")
        return text

    user_message = text
    if tone_hint:
        user_message = (
            f"[Context: {tone_hint}]\n"
            f"Use this context to choose tone (terser when tired/late; "
            f"warmer when energized/morning). Do not mention the context "
            f"in the output. Reword the message below.\n\n"
            f"{text}"
        )

    try:
        # Keep max_tokens proportional to the input — concierge should match
        # the original within ~20%. Cap at 1024 so a runaway expansion
        # can't blow up cost.
        budget = max(256, min(1024, int(len(text) / 2)))
        resp = cast(Any, client.create(
            max_tokens=budget,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}],
        ))
    except Exception as exc:
        logger.debug(f"concierge_wrapper: LLM call failed: {exc}")
        return text

    try:
        rewritten = (resp.choices[0].message.content or "").strip()
    except Exception:
        return text

    if not rewritten:
        return text

    # Guard against a runaway model that ignores the length constraint —
    # if the rewrite is more than 2x the original, fall back. Better the
    # blunt original than a 5-paragraph monologue.
    if len(rewritten) > max(80, len(text) * 2):
        logger.info("concierge_wrapper: rewrite exceeded 2x length, using original")
        return text

    # A capped rewrite can terminate normally while still truncating a long
    # answer.  Research/report callers bypass the concierge entirely, and this
    # guard protects any other substantial response that reaches it.
    if len(text) >= 400 and len(rewritten) < int(len(text) * 0.75):
        logger.warning(
            "concierge_wrapper: rewrite lost more than 25%% of content; using original"
        )
        return text

    original_urls = {
        match.group(0).rstrip(".,;:") for match in _URL_RE.finditer(text)
    }
    rewritten_urls = {
        match.group(0).rstrip(".,;:") for match in _URL_RE.finditer(rewritten)
    }
    if not original_urls.issubset(rewritten_urls):
        logger.warning(
            "concierge_wrapper: rewrite changed or dropped source URL(s); using original"
        )
        return text

    # Safety guard: every epistemic label in the input must survive the
    # rewrite. Dropping `[Inference]` / `[Speculation]` / `[Unverified]`
    # would smuggle uncertain content out as if it were verified — a
    # constitutional violation. Better the blunt original than a polished
    # falsehood.
    if not _epistemic_labels_preserved(text, rewritten):
        logger.warning(
            "concierge_wrapper: rewrite dropped epistemic label(s); using original"
        )
        return text

    return rewritten


def _epistemic_labels_preserved(original: str, rewritten: str) -> bool:
    """Return True when every epistemic label occurrence in ``original``
    is also present in ``rewritten`` (count-based, case-insensitive,
    tolerant of markdown bolding like ``**[Inference]**``).

    Count-based rather than presence-based because the constitution
    requires per-claim labeling: a response with three `[Inference]`
    claims must still have three `[Inference]` claims after rewriting.
    """
    orig_lower = original.lower()
    rewritten_lower = rewritten.lower()
    for label in _EPISTEMIC_LABELS:
        needle = label.lower()
        if orig_lower.count(needle) > rewritten_lower.count(needle):
            return False
    return True
