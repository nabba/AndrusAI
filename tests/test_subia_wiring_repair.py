"""SubIA wiring repair: real outcomes, stored episodes, closed predictions, marker.

Before this repair the live self recorded every task as a success (the hook
adapter dropped the ``success`` flag and the loop defaulted to True), stored no
episode (no memory client was attached), never closed a prediction, and left
``continuity_marker`` empty. These tests drive the production wiring, not
hand-built loops, so the same gaps cannot reopen unnoticed.
"""

from __future__ import annotations

import fcntl
import gc
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

for _mod in ("psycopg2", "psycopg2.pool", "psycopg2.extras",
             "app.memory.chromadb_manager"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

import pytest

from app import subjective_request
from app.crews import lifecycle
from app.crews.outcome import NoAnswer, clear_no_answer, record_no_answer
from app.lifecycle_hooks import HookContext, HookPoint, HookRegistry
from app.subia import live_integration, persistence
from app.subia.kernel import (
    Prediction,
    SubjectivityKernel,
    get_active_kernel,
    set_active_kernel,
)
from app.subjective_request import (
    SubjectiveRequestEnvelope,
    begin_subjective_request,
    report_reply,
)

REPO = Path(__file__).resolve().parents[1]
bind_crews = live_integration._bind_crew_lifecycle_stubs   # `live` replaces it
CRASH_REPLY = (
    "Something went wrong processing your request. The self-healing system is "
    "analyzing the error and will attempt a fix. Please try again shortly."
)
GOOD_PREDICTION = json.dumps(
    {"world_changes": {"task_succeeds": True}, "confidence": 0.8},
)


@pytest.fixture
def self_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every SubIA self file at a private directory."""
    from app import paths

    monkeypatch.setattr(persistence, "KERNEL_STATE", tmp_path / "kernel-state.md")
    monkeypatch.setattr(persistence, "HOT_MD", tmp_path / "hot.md")
    monkeypatch.setattr(
        paths, "SUBIA_EPISODES_FULL", tmp_path / "episodes-full.jsonl",
        raising=False,
    )
    monkeypatch.setattr(
        paths, "SUBIA_EPISODES_CURATED", tmp_path / "episodes-curated.jsonl",
        raising=False,
    )
    return tmp_path


@pytest.fixture
def live(self_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """SubIA enabled exactly as the gateway enables it, on a real registry."""
    registry = HookRegistry()
    monkeypatch.setattr("app.lifecycle_hooks.get_registry", lambda: registry)
    monkeypatch.setattr(
        live_integration, "_bind_crew_lifecycle_stubs", lambda hooks: None,
    )
    previous = get_active_kernel()
    llm = SimpleNamespace(call=lambda prompt: GOOD_PREDICTION)
    state = live_integration.enable_subia_hooks(
        feature_flag=True, hook_registry=registry, llm=llm,
    )
    assert state.registered, state.reason
    yield SimpleNamespace(state=state, kernel=state.kernel, registry=registry,
                          dir=self_dir)
    set_active_kernel(previous)


def _request(n: int, reply: object, *, success: bool = True) -> None:
    envelope = SubjectiveRequestEnvelope(f"task {n}", request_id=f"request:{n}")
    envelope.begin()
    envelope.finalize(reply, success=success)


def _predictor(reply: str):
    """The production predictor, with the model's reply fixed."""
    from app.subia.prediction.llm_predict import build_llm_predict_fn
    return build_llm_predict_fn(llm=SimpleNamespace(call=lambda _prompt: reply))


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


# ── Acceptance ───────────────────────────────────────────────────

def test_thirty_crashes_are_thirty_failures_and_thirty_episodes(live) -> None:
    for n in range(30):
        _request(n, CRASH_REPLY, success=False)

    log = live.kernel.self_state.agency_log
    assert [entry["success"] for entry in log] == [False] * 30
    assert live.kernel.homeostasis.variables["progress"] < 0.5
    assert live.kernel.homeostasis.variables["coherence"] < 0.5
    episodes = _rows(live.dir / "episodes-full.jsonl")
    assert len(episodes) == 30
    assert all(episode["success"] is False for episode in episodes)
    pending = live.kernel.consolidation_buffer.pending_episodes
    assert all(episode["wrote_full"] for episode in pending)
    assert [p.resolved for p in live.kernel.predictions] == [True] * 30

    # The periodic reflection ran, and wrote next to the other test files.
    from app.subia.safety import narrative_audit
    from app.subia.wiki_surface import consciousness_state
    assert consciousness_state.CONSCIOUSNESS_STATE.exists()
    assert narrative_audit._AUDIT_LOG.exists()


def test_real_successes_still_raise_progress(live) -> None:
    for n in range(5):
        _request(n, f"Here is the finished comparison number {n}.")

    assert [e["success"] for e in live.kernel.self_state.agency_log] == [True] * 5
    assert live.kernel.homeostasis.variables["progress"] > 0.5


# ── Outcomes ─────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("reported", "text", "error", "expected"),
    [
        (True, "The report is ready.", "", True),
        (False, "The report is ready.", "", False),
        (True, "", "", False),
        (True, "The report is ready.", "TimeoutError()", False),
        (True, "Sorry, an error occurred processing your request. "
               "Please try again.", "", False),
        (True, "Sorry \u2014 your request stalled (no LLM activity).", "", False),
        (None, "ERROR: tool crashed, no answer produced", "", False),
        (None, "Traceback (most recent call last):\n  File", "", False),
        (True, NoAnswer("creative", "it hit its budget").user_message(), "", False),
        (True, "\u26a0\ufe0f Router LLM is currently unavailable \u2014 every "
               "candidate model in the cascade failed.", "", False),
        (True, "\u26a0\ufe0f Today's OpenRouter budget is exhausted \u2014 the "
               "router can't run.", "", False),
        (True, "[ARTIFACT VERIFICATION FAILED]\nThis task was", "", False),
        (True, "Crew pim failed: name 'x' is not defined", "", False),
        (True, "Budget exceeded for research in 2026-12", "", False),
        (True, "Budget exceeded", "", False),
        (True, "Constitutional violation: 'deceive' detected in action", "", False),
        (True, "Research failed: no sub-agents returned results.", "", False),
        (True, "I cannot complete this request as given.", "", None),
        (True, "I\u2019m withholding the draft because adversarial review found an "
               "unresolved critical quality issue: no source.", "", None),
        (True, "I'm pausing on this recommendation: the source is weak.", "", None),
        (None, "Some text with no reported outcome.", "", None),
        ("yes", "Some text with a non-boolean flag.", "", None),
        (True, "Sorry for the delay. The totals are below.", "", True),
        (True, "Errors in Q3 fell by 12%.", "", True),
        (True, "Budget exceeded for marketing in Q3: 12 000 EUR over.", "", True),
        (True, "Constitutional violation: the court found one in 2019.", "", True),
        (True, "The crew failed: that is how the film ends.", "", True),
        (True, "\u26a0\ufe0f Today's storm warning covers Harjumaa.", "", True),
        (True, "The first step didn't produce much, the second did.", "", True),
    ],
)
def test_outcome_needs_evidence(reported, text, error, expected) -> None:
    from app.subia.hooks import resolve_outcome

    assert resolve_outcome(reported, text, error).success is expected


def test_failure_replies_match_what_the_system_really_sends() -> None:
    """If a sender rewords its apology, this fails instead of the self lying."""
    from app.subia.hooks import SYSTEM_FAILURE_REPLIES

    sources = "".join(
        (REPO / name).read_text(encoding="utf-8")
        for name in (
            "app/main.py", "app/agents/commander/orchestrator.py",
            "app/lifecycle_hooks.py", "app/control_plane/budgets.py",
            "app/crews/research_crew.py", "app/crews/dossier_crew.py",
            "app/crews/tech_radar_crew.py", "app/crews/retrospective_crew.py",
        )
    ).lower().replace("\u2014", "-")
    missing = [reply for reply in SYSTEM_FAILURE_REPLIES if reply not in sources]
    assert missing == []

    # The ones matched by pattern, with the sample wording used above.
    assert "today's {provider_name} budget is exhausted " in sources
    assert "crew {crew_name} failed: " in sources
    assert "budget exceeded for {agent_role} in {period}" in sources
    assert "constitutional violation: '{violation}' detected in action" in sources
    assert "i\u2019m withholding the draft because " in (
        REPO / "app/crews/critic_crew.py").read_text(encoding="utf-8").lower()
    assert "i tried to answer your request but couldn't " in (
        REPO / "app/recovery/strategies/forge_queue.py"
    ).read_text(encoding="utf-8").lower()
    assert "i'm pausing on this recommendation: " in (
        REPO / "app/epistemic/orchestrator_hook.py"
    ).read_text(encoding="utf-8").lower()


def test_error_reply_reported_as_success_is_recorded_as_failure(live) -> None:
    # main.py finalizes every non-raising path with success=True.
    _request(1, "Sorry, I had trouble understanding that request. "
                "Please try again.", success=True)
    assert live.kernel.self_state.agency_log[-1]["success"] is False


@pytest.mark.parametrize(
    ("reply", "expected"),
    [("Here is the table.", True), ("", False), (None, False),
     (NoAnswer("creative", "it hit its budget").user_message(), False),
     ("I can't open that file.", None)],
)
def test_reworded_reply_keeps_the_commanders_outcome(
    live, reply: str | None, expected: bool | None,
) -> None:
    # main.py may let a model reword the reply before it finalizes it.
    envelope = begin_subjective_request("task", request_id="request:reworded")
    report_reply("request:reworded", reply)
    envelope.finalize("A friendlier way to put it.", success=True)

    assert live.kernel.self_state.agency_log[-1]["success"] is expected


def test_reply_sent_before_the_commander_finished_is_a_failure(live) -> None:
    # It may not even have started: every worker can be busy.
    envelope = begin_subjective_request("task", request_id="request:slow")
    envelope.finalize("This one took too long, please try again.", success=True)
    report_reply("request:slow", "The late answer nobody saw.")

    assert [e["success"] for e in live.kernel.self_state.agency_log] == [False]
    assert "request:slow" not in subjective_request._awaiting


def test_answer_that_comes_after_the_time_out_does_not_count(
    live, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.personality import concierge_wrapper

    monkeypatch.setattr(
        "app.runtime_settings.get_concierge_persona_enabled", lambda: True)
    monkeypatch.setattr(
        concierge_wrapper, "_rewrite_with_llm",
        lambda text, **_kwargs: f"Hey! {text}")
    assert concierge_wrapper.apply_concierge(
        "The comparison is finished.") == "Hey! The comparison is finished."

    envelope = begin_subjective_request("task", request_id="request:late")
    report_reply("request:late", "The comparison is finished.")
    apology = "Sorry \u2014 your request stalled (no LLM activity for minutes)."
    envelope.finalize(concierge_wrapper.apply_concierge(apology), success=True)
    assert live.kernel.self_state.agency_log[-1]["success"] is False


def test_abandoned_request_is_not_kept() -> None:
    begin_subjective_request("task", request_id="request:abandoned")
    gc.collect()
    assert "request:abandoned" not in subjective_request._awaiting


def test_missing_reply_is_a_failure(live) -> None:
    begin_subjective_request("task").finalize(None, success=True)
    assert live.kernel.self_state.agency_log[-1]["success"] is False


def _gives_up() -> str:
    record_no_answer("deep_research", "the gate did not clear the draft")
    return "I completed the research passes, but the gate did not clear it."


@pytest.mark.parametrize(
    ("work", "expected"),
    [(lambda: "Here is the finished comparison.", True),
     (_gives_up, False),
     (lambda: "", False),
     (lambda: "I can't open that file.", None)],
)
def test_crew_started_without_the_commander_is_judged_too(
    live, monkeypatch: pytest.MonkeyPatch,
    work: Callable[[], str], expected: bool | None,
) -> None:
    for event in ("started", "completed", "failed"):
        monkeypatch.setattr(
            lifecycle.crew_events, f"fire_crew_{event}", lambda _ctx: None)
    for name in ("subia_pre_task", "subia_post_task"):   # undone afterwards
        monkeypatch.setattr(lifecycle, name, getattr(lifecycle, name))
    bind_crews(live.state.hooks)

    record_no_answer("creative", "an earlier crew")   # must not count here
    try:
        with lifecycle.crew_lifecycle("research", "researcher", "t") as ctx:
            ctx.set_outcome(work())
    finally:
        clear_no_answer()
    assert live.kernel.self_state.agency_log[-1]["success"] is expected


def test_unknown_outcome_moves_nothing(live) -> None:
    ctx = HookContext(
        hook_point=HookPoint.ON_COMPLETE, agent_id="commander",
        task_description="t", data={"result": "text without an outcome"},
        metadata={"task_id": "x", "operation_type": "user_interaction"},
    )
    live.registry.execute(HookPoint.ON_COMPLETE, ctx)

    assert live.kernel.self_state.agency_log[-1]["success"] is None
    assert live.kernel.homeostasis.variables["progress"] == 0.5
    assert live.kernel.homeostasis.variables["coherence"] == 0.5


def test_failed_crew_step_is_recorded_as_failure(live) -> None:
    ctx = HookContext(
        hook_point=HookPoint.ON_COMPLETE, agent_id="research",
        task_description="t", data={"result": "partial notes", "success": False},
        metadata={"task_id": "c", "operation_type": "crew_kickoff"},
    )
    live.registry.execute(HookPoint.ON_COMPLETE, ctx)
    assert live.kernel.self_state.agency_log[-1]["success"] is False


# ── Predictions ──────────────────────────────────────────────────

def test_overlapping_tasks_close_their_own_prediction(live) -> None:
    first = SubjectiveRequestEnvelope("first", request_id="request:first")
    second = SubjectiveRequestEnvelope("second", request_id="request:second")
    first.begin()
    second.begin()
    one, two = live.kernel.predictions
    first.finalize(CRASH_REPLY, success=False)

    assert (one.resolved, two.resolved) == (True, False)
    assert one.actual_outcome["success"] is False
    assert one.prediction_error == pytest.approx(0.8)

    second.finalize("All done, here is the table.")
    assert two.prediction_error == pytest.approx(0.2)
    episodes = _rows(live.dir / "episodes-full.jsonl")
    assert [e["prediction_error"] for e in episodes] == pytest.approx([0.8, 0.2])


@pytest.mark.parametrize(
    ("expected", "happened", "error"),
    [(True, True, 0.1), (True, False, 0.9), (False, False, 0.1),
     (False, True, 0.9), (None, True, None), ("yes", True, None)],
)
def test_prediction_is_scored_against_what_it_said(
    live, expected: object, happened: bool, error: float | None,
) -> None:
    reply = json.dumps(
        {"world_changes": {"task_succeeds": expected}, "confidence": 0.9})
    live.state.loop._predict_fn = _predictor(reply)
    _request(1, "Here is the table.", success=happened)

    prediction = live.kernel.predictions[-1]
    assert prediction.resolved is True
    assert prediction.prediction_error == (
        None if error is None else pytest.approx(error))


def test_missing_prediction_is_closed_but_never_scored_or_cached() -> None:
    from app.subia.hooks import SubIALifecycleHooks
    from app.subia.loop import SubIALoop
    from app.subia.prediction.cache import PredictionCache, cached_predict_fn
    from app.subia.prediction.llm_predict import build_llm_predict_fn

    cache = PredictionCache(min_uses=1)
    predict = cached_predict_fn(
        build_llm_predict_fn(llm=SimpleNamespace(call=lambda p: "no json here")),
        cache,
    )
    kernel = SubjectivityKernel()
    hooks = SubIALifecycleHooks(SubIALoop(kernel=kernel, predict_fn=predict))
    agent = SimpleNamespace(role="researcher")
    for n in range(3):
        task = SimpleNamespace(description="same task", id=f"t{n}")
        hooks.pre_task(agent, task)
        hooks.post_task(agent, task, {"success": False, "summary": "crashed"})

    assert all(p.resolved for p in kernel.predictions)
    assert all(p.prediction_error is None for p in kernel.predictions)
    assert cache.stats()["entries"] == 0


def test_closed_prediction_is_not_shown_as_open() -> None:
    from app.subia.introspection.topics.predictions import format_section

    shown = format_section({"recent_predictions": [
        {"operation": "a", "resolved": True, "prediction_error": None},
        {"operation": "b", "resolved": False, "prediction_error": None},
        {"operation": "c", "resolved": True, "prediction_error": 0.0},
    ]}).splitlines()[-3:]
    assert [line.split("conf=None ")[1] for line in shown] == [
        "(closed, not scored)", "(unresolved)", "error=0.0"]


def test_real_errors_reach_the_prediction_cache() -> None:
    from app.subia.prediction.cache import PredictionCache, cached_predict_fn

    def predict(_ctx: dict) -> Prediction:
        return Prediction(
            id="live", operation="o", predicted_outcome={"task_succeeds": True},
            predicted_self_change={}, predicted_homeostatic_effect={},
            confidence=0.9, created_at="",
        )

    cache = PredictionCache(min_uses=1)
    cached = cached_predict_fn(predict, cache)
    ctx = {"agent_role": "researcher", "task_description": "task"}
    cached(ctx)
    before = cached(ctx).confidence
    cached.record_outcome("live", False)
    assert cached(ctx).confidence < before


def test_correct_predictions_do_not_wear_the_cache_out() -> None:
    from app.subia.prediction.cache import PredictionCache, cached_predict_fn

    def predict(_ctx: dict) -> Prediction:
        return Prediction(
            id="live", operation="o", predicted_outcome={"task_succeeds": True},
            predicted_self_change={}, predicted_homeostatic_effect={},
            confidence=0.8, created_at="",
        )

    cached = cached_predict_fn(predict, PredictionCache(min_uses=1))
    ctx = {"agent_role": "researcher", "task_description": "task"}
    cached.record_outcome(cached(ctx).id, True)
    for _ in range(50):
        cached.record_outcome(cached(ctx).id, True)
    assert cached(ctx).confidence == pytest.approx(0.64)


def test_entry_that_keeps_being_wrong_is_replaced() -> None:
    from app.subia.prediction.cache import PredictionCache, cached_predict_fn

    asked: list[Prediction] = []

    def predict(_ctx: dict) -> Prediction:
        asked.append(Prediction(
            id=f"live{len(asked)}", operation="o",
            predicted_outcome={"task_succeeds": not asked},
            predicted_self_change={}, predicted_homeostatic_effect={},
            confidence=0.9, created_at="",
        ))
        return asked[-1]

    cache = PredictionCache()   # production settings
    cached = cached_predict_fn(predict, cache)
    ctx = {"agent_role": "researcher", "task_description": "task"}
    # Every answer after the first is right, but the first one is served.
    for _ in range(10):
        cached.record_outcome(cached(ctx).id, False)
    assert cache.stats()["accuracy_evictions"] == 1
    assert cached(ctx).predicted_outcome == {"task_succeeds": False}


def test_late_result_does_not_score_a_replacement_entry() -> None:
    from app.subia.prediction.cache import PredictionCache, cached_predict_fn

    made: list[Prediction] = []

    def predict(_ctx: dict) -> Prediction:
        made.append(Prediction(
            id=f"p{len(made)}", operation="o",
            predicted_outcome={"task_succeeds": True}, predicted_self_change={},
            predicted_homeostatic_effect={}, confidence=0.9, created_at="",
        ))
        return made[-1]

    cached = cached_predict_fn(
        predict, PredictionCache(max_entries=1, min_uses=1))
    research = {"agent_role": "r", "task_description": "research it"}
    first = cached(research)
    cached({"agent_role": "r", "task_description": "write it"})   # evicts it
    second = cached(research)                                     # a new entry
    assert first.id != second.id

    before = cached(research).confidence
    cached.record_outcome(first.id, False)
    assert cached(research).confidence == before
    cached.record_outcome(second.id, False)
    assert cached(research).confidence < before


# ── Episode store ────────────────────────────────────────────────

def test_new_episode_can_be_recalled_in_idle_time(
    live, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.subia.idle import production_adapters

    shared = [{"memory": "shared one"}, {"memory": "shared two"}]
    monkeypatch.setattr(
        production_adapters, "_search_shared_pool", lambda query, limit: shared)
    _request(1, "Compared the ticket prices for the spring concerts.")

    recall = production_adapters._reverie_adapters().mem0_full_search
    found = recall("ticket prices", 2)
    assert found[0]["result_summary"].startswith("Compared the ticket prices")
    assert found[1:] == shared[:1]
    assert recall("unrelated topic", 3) == shared


def test_overlooked_episodes_can_be_listed_and_promoted(tmp_path: Path) -> None:
    from app.subia.memory.dual_tier import DualTierMemoryAccess
    from app.subia.memory.episode_store import EpisodeStore

    full = EpisodeStore(tmp_path / "full.jsonl")
    curated = EpisodeStore(tmp_path / "curated.jsonl")
    weak = {"result_summary": "said hello", "significance": 0.1}
    kept = {"result_summary": "compared ticket prices", "significance": 0.4}
    full.add(weak)
    record_id = full.add(kept)
    access = DualTierMemoryAccess(mem0_curated=curated, mem0_full=full)

    assert [r["id"] for r in access.find_overlooked()] == [record_id]
    assert access.promote_to_curated(record_id, reason="matters now")
    assert access.find_overlooked() == []
    assert access.recall("ticket")[0]["promoted_reason"] == "matters now"

def test_episode_store_survives_reopen_and_finds_records(tmp_path: Path) -> None:
    from app.subia.memory.episode_store import EpisodeStore

    path = tmp_path / "episodes.jsonl"
    store = EpisodeStore(path)
    tickets = store.add({"result_summary": "compared ticket prices", "n": 1})
    weather = store.add({"result_summary": "checked the weather", "n": 2})
    with path.open("a") as handle:
        handle.write("{half a line\n")

    reopened = EpisodeStore(path)
    assert reopened.count() == 2
    assert reopened.get(weather)["n"] == 2
    assert reopened.get("missing") is None
    assert reopened.search("ticket prices", limit=1)[0]["id"] == tickets

    reopened.update(tickets, {**reopened.get(tickets), "promoted_to_curated": True})
    assert reopened.count() == 2
    assert EpisodeStore(path).get(tickets)["promoted_to_curated"] is True


def test_episode_store_does_not_swallow_a_failed_write(tmp_path: Path) -> None:
    from app.subia.memory.episode_store import EpisodeStore

    (tmp_path / "blocked").write_text("a file, not a folder")
    with pytest.raises(OSError):
        EpisodeStore(tmp_path / "blocked" / "episodes.jsonl").add({"a": 1})


def test_cut_off_episode_does_not_damage_the_next_one(tmp_path: Path) -> None:
    from app.subia.memory.episode_store import EpisodeStore

    path = tmp_path / "episodes.jsonl"
    path.write_text('{"id":"half')
    store = EpisodeStore(path)
    assert store.get(store.add({"result_summary": "piletid m\u00fc\u00fcdud"}))
    assert store.search("m\u00fc\u00fcdud")


def test_failed_memory_write_is_reported(caplog) -> None:
    from app.subia.memory.consolidator import consolidate

    class Broken:
        def add(self, _record: dict) -> str:
            raise OSError("disk full")

    with caplog.at_level("WARNING"):
        outcome = consolidate(
            SubjectivityKernel(), {"summary": "s"}, "r", "ingest",
            mem0_full=Broken(),
        )
    assert outcome.wrote_full is False
    assert "disk full" in caplog.text


# ── Continuity marker ────────────────────────────────────────────

def _save(loops: int, kernel: SubjectivityKernel | None = None) -> SubjectivityKernel:
    kernel = kernel or SubjectivityKernel()
    kernel.loop_count = loops
    kernel.self_state.agency_log.append({"summary": f"loop {loops}", "success": True})
    persistence.save_kernel_state(kernel)
    return kernel


def test_marker_links_each_save_to_the_previous_one(self_dir: Path) -> None:
    kernel = _save(1)
    first = kernel.self_state.identity["continuity_marker"]
    _save(2, kernel)
    second = kernel.self_state.identity["continuity_marker"]

    assert first and second and first != second
    assert kernel.self_state.identity["continuity_previous"] == first
    assert persistence.verify_kernel_state().status == "verified"
    loaded = persistence.load_kernel_state()
    assert loaded.self_state.identity["continuity_marker"] == second
    assert "continuity_last_break" not in loaded.self_state.identity

    # A restarted process carries the same chain on.
    _save(3, loaded)
    assert loaded.self_state.identity["continuity_previous"] == second
    assert persistence.verify_kernel_state().status == "verified"


def test_edited_self_is_noticed_and_remembered(self_dir: Path, caplog) -> None:
    _save(1)
    path = persistence.KERNEL_STATE
    path.write_text(path.read_text().replace('"success":true', '"success":false'))

    assert persistence.verify_kernel_state().status == "broken"
    with caplog.at_level("ERROR"):
        kernel = persistence.load_kernel_state()
    assert "continuity" in caplog.text
    assert kernel.loop_count == 1  # still loads: a broken chain must not stop boot
    _save(2, kernel)
    assert persistence.verify_kernel_state().status == "verified"
    assert persistence.load_kernel_state().self_state.identity[
        "continuity_last_break"]["detail"]


def test_older_copy_of_the_self_is_noticed(self_dir: Path) -> None:
    kernel = _save(1)
    old = persistence.KERNEL_STATE.read_text()
    _save(2, kernel)
    _save(3, kernel)
    persistence.KERNEL_STATE.write_text(old)
    assert persistence.verify_kernel_state().status == "broken"


def test_deleted_or_unmarked_self_is_noticed_once_a_chain_exists(
    self_dir: Path,
) -> None:
    kernel = _save(1)
    marker = kernel.self_state.identity["continuity_marker"]
    text = persistence.KERNEL_STATE.read_text()
    persistence.KERNEL_STATE.write_text(text.replace(f'"{marker}"', "null"))
    assert persistence.verify_kernel_state().status == "broken"
    persistence.KERNEL_STATE.unlink()
    assert persistence.verify_kernel_state().status == "broken"
    assert persistence.load_kernel_state().loop_count == 0


def test_self_saved_before_markers_loads_cleanly(self_dir: Path, caplog) -> None:
    kernel = SubjectivityKernel(loop_count=101)
    persistence.KERNEL_STATE.write_text(
        persistence.serialize_kernel_to_markdown(kernel),
    )
    assert persistence.verify_kernel_state().status == "unmarked"
    with caplog.at_level("ERROR"):
        assert persistence.load_kernel_state().loop_count == 101
    assert caplog.text == ""


def test_failed_saves_are_not_mistaken_for_tampering(
    self_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = _save(1)

    def crash(*_args: object) -> None:
        raise OSError("power lost")

    # Before the file lands: the previous self is still there, intact.
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "safe_write", crash)
        with pytest.raises(OSError):
            _save(2, kernel)
    assert persistence.verify_kernel_state().status == "verified"
    assert persistence.load_kernel_state().loop_count == 1

    # After the file but before the chain entry, however many times.
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "append_jsonl", crash)
        for loop in (3, 4, 5):
            with pytest.raises(OSError):
                _save(loop, kernel)
            assert persistence.verify_kernel_state().status == "interrupted"
    _save(6, kernel)
    assert persistence.verify_kernel_state().status == "verified"


def test_two_processes_saving_at_once_do_not_look_like_tampering(
    self_dir: Path,
) -> None:
    script = (
        "import sys; from pathlib import Path\n"
        "from app.subia import persistence as p\n"
        "from app.subia.kernel import SubjectivityKernel\n"
        "p.KERNEL_STATE = Path(sys.argv[1]) / 'kernel-state.md'\n"
        "p.HOT_MD = Path(sys.argv[1]) / 'hot.md'\n"
        "for n in range(40):\n"
        "    p.save_kernel_state(SubjectivityKernel(loop_count=n))\n"
        "    status = p.verify_kernel_state()\n"
        "    assert status.status == 'verified', status\n"
    )
    savers = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(self_dir)], cwd=REPO,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    errors = [saver.communicate(timeout=60)[1] for saver in savers]
    assert [saver.returncode for saver in savers] == [0, 0], errors

    chain = _rows(self_dir / "continuity-chain.jsonl")
    assert len(chain) == 80
    assert [row["previous"] for row in chain[1:]] == [
        row["marker"] for row in chain[:-1]]


def test_half_written_chain_line_does_not_break_the_next_save(
    self_dir: Path,
) -> None:
    kernel = _save(1)
    with (self_dir / "continuity-chain.jsonl").open("a") as handle:
        handle.write('{"at":"2026-')
    assert persistence.verify_kernel_state().status == "verified"
    _save(2, kernel)
    assert persistence.verify_kernel_state().status == "verified"


def test_marker_covers_items_stamped_while_saving(self_dir: Path) -> None:
    from app.subia.scene.buffer import WorkspaceItem

    kernel = SubjectivityKernel()
    kernel.scene.append(WorkspaceItem(content="surprise \u00f5un"))
    _save(1, kernel)
    assert persistence.verify_kernel_state().status == "verified"


def test_gateway_start_reports_memory_and_continuity(live) -> None:
    assert live.state.memory_attached is True
    assert live.state.continuity == "absent"


# ── Keeping test data out of the live self ───────────────────────

def test_every_test_is_kept_away_from_the_live_self() -> None:
    from app import paths

    from app.subia.connections import training_signal
    from app.subia.safety import narrative_audit
    from app.subia.inquiry import scheduler
    from app.subia.wiki_surface import consciousness_state

    assert scheduler._enabled() is False   # its job writes to the live wiki
    for path in (persistence.KERNEL_STATE, persistence.HOT_MD,
                 paths.SUBIA_EPISODES_FULL, paths.SUBIA_EPISODES_CURATED,
                 consciousness_state.CONSCIOUSNESS_STATE,
                 narrative_audit._AUDIT_LOG,
                 training_signal.get_emitter().queue_path):
        assert not path.is_relative_to(paths.WORKSPACE_ROOT), path


def test_cleanup_removes_only_the_leaked_fixtures(self_dir: Path) -> None:
    from scripts.remove_subia_test_fixtures import clean
    from tests.test_phase7_memory import _rich_kernel

    def write(kernel: SubjectivityKernel) -> bytes:
        persistence.KERNEL_STATE.write_text(
            persistence.serialize_kernel_to_markdown(kernel))
        return persistence.KERNEL_STATE.read_bytes()

    kernel = _rich_kernel()
    fixture = kernel.self_state.active_commitments[0]
    kernel.self_state.active_commitments.append(
        replace(fixture, description="investor memo for the real round"))
    kernel.scene.append(replace(kernel.scene[0], summary="a real finding"))
    kernel.self_state.agency_log += [
        {"summary": "done", "success": True}, {"summary": "done", "success": True}]
    before = write(kernel)

    expected = ["commitment c1", "prediction p1", "scene item s1",
                "scene item s2", 'action "done"']
    assert clean(apply=False).removed == expected
    assert persistence.KERNEL_STATE.read_bytes() == before

    report = clean(apply=True)
    assert report.removed == expected
    assert report.backup is not None and report.backup.read_bytes() == before
    cleaned = persistence.load_kernel_state()
    assert [c.description for c in cleaned.self_state.active_commitments] == [
        "investor memo for the real round"]
    assert [i.summary for i in cleaned.scene] == ["a real finding"]
    assert len(cleaned.self_state.agency_log) == 1
    assert cleaned.predictions == []
    assert cleaned.homeostasis == kernel.homeostasis
    assert persistence.verify_kernel_state().status == "verified"
    assert clean(apply=True).removed == []

    # A real "done" without the fixture beside it is left alone.
    real = SubjectivityKernel()
    real.self_state.agency_log.append({"summary": "done", "success": True})
    persistence.save_kernel_state(real)
    assert clean(apply=True).removed == []


def test_cleanup_leaves_lists_that_may_have_dropped_the_test_entry(
    self_dir: Path,
) -> None:
    from scripts.remove_subia_test_fixtures import clean
    from tests.test_phase7_memory import _rich_kernel

    kernel = _rich_kernel()
    kernel.self_state.agency_log += [{"summary": "done", "success": True}] * 200
    kernel.consolidation_buffer.pending_episodes += [
        {"result_summary": "done"}] * 100
    persistence.save_kernel_state(kernel)

    removed = clean(apply=True).removed
    assert "commitment c1" in removed
    assert not [label for label in removed if "done" in label]
    cleaned = persistence.load_kernel_state()
    assert len(cleaned.self_state.agency_log) == 200
    assert len(cleaned.consolidation_buffer.pending_episodes) == 100


def test_two_cleanups_at_once_keep_the_uncleaned_backup(
    self_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    from concurrent.futures import ThreadPoolExecutor, wait

    from scripts.remove_subia_test_fixtures import clean
    from tests.test_phase7_memory import _rich_kernel

    persistence.save_kernel_state(_rich_kernel())
    before = persistence.KERNEL_STATE.read_bytes()
    copy, second = shutil.copy2, []

    def copy_while_another_runs(source: Path, target: Path) -> None:
        if not second:
            second.append(pool.submit(clean, apply=True))
            wait(second, timeout=0.3)
        copy(source, target)

    monkeypatch.setattr(shutil, "copy2", copy_while_another_runs)
    with ThreadPoolExecutor() as pool:
        first = clean(apply=True)
        assert second[0].result().removed == []
    assert first.backup is not None and first.backup.read_bytes() == before


def test_stuck_program_does_not_block_the_saved_self(
    self_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.remove_subia_test_fixtures import clean

    persistence.save_kernel_state(SubjectivityKernel(loop_count=7))
    monkeypatch.setattr(persistence, "_LOCK_WAIT_S", 0.1)
    before = {path.name: path.read_bytes() for path in self_dir.iterdir()}

    with persistence._chain_path().open("rb") as other_program:
        fcntl.flock(other_program, fcntl.LOCK_EX)
        for attempt in (
            lambda: clean(apply=False),
            lambda: clean(apply=True),
            lambda: persistence.save_kernel_state(SubjectivityKernel()),
        ):
            with pytest.raises(persistence.StateLockedError, match="in use"):
                attempt()
        # Starting with an empty self would be worse than an unlocked read.
        assert persistence.load_kernel_state().loop_count == 7
    assert {p.name: p.read_bytes() for p in self_dir.iterdir()} == before

    persistence.save_kernel_state(SubjectivityKernel(loop_count=8))
    assert persistence.verify_kernel_state().status == "verified"


def test_stuck_thread_does_not_block_the_saved_self(
    self_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from scripts.remove_subia_test_fixtures import clean

    persistence.save_kernel_state(SubjectivityKernel(loop_count=7))
    monkeypatch.setattr(persistence, "_LOCK_WAIT_S", 0.1)
    before = {path.name: path.read_bytes() for path in self_dir.iterdir()}
    saving, let_go = Event(), Event()

    def stuck_save() -> None:
        with persistence._state_lock(write=True):
            saving.set()
            let_go.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        stuck = pool.submit(stuck_save)
        try:
            assert saving.wait(5)
            for attempt in (
                lambda: clean(apply=False),
                lambda: clean(apply=True),
                lambda: persistence.save_kernel_state(SubjectivityKernel()),
            ):
                with pytest.raises(persistence.StateLockedError, match="in use"):
                    attempt()
            assert not stuck.done()
            assert persistence.load_kernel_state().loop_count == 7
        finally:
            let_go.set()
        stuck.result(5)
    assert {p.name: p.read_bytes() for p in self_dir.iterdir()} == before

    persistence.save_kernel_state(SubjectivityKernel(loop_count=8))
    assert persistence.verify_kernel_state().status == "verified"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write to any file")
def test_cleanup_stops_when_it_cannot_lock_the_self(self_dir: Path) -> None:
    from scripts.remove_subia_test_fixtures import clean

    kernel = SubjectivityKernel()
    kernel.predictions.append(Prediction(
        id="p1", operation="researcher:ingest", predicted_outcome={},
        predicted_self_change={}, predicted_homeostatic_effect={},
        confidence=0.7, created_at="", prediction_error=0.6,
    ))
    persistence.save_kernel_state(kernel)
    before = {path.name: path.read_bytes() for path in self_dir.iterdir()}
    persistence._chain_path().chmod(0o444)
    try:
        assert clean(apply=False).removed == ["prediction p1"]
        with pytest.raises(persistence.StateLockedError, match="opened"):
            clean(apply=True)
    finally:
        persistence._chain_path().chmod(0o644)
    assert {p.name: p.read_bytes() for p in self_dir.iterdir()} == before


def test_cleanup_refuses_a_damaged_self(self_dir: Path) -> None:
    from scripts.remove_subia_test_fixtures import clean

    persistence.KERNEL_STATE.write_text("not a kernel")
    with pytest.raises(RuntimeError):
        clean(apply=True)
    assert persistence.KERNEL_STATE.read_text() == "not a kernel"
