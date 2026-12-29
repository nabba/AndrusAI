"""No library may lose, mix up or bring back text without saying so.

Regression tests for the memory review of December 2026. They use a real
ChromaDB in a temporary directory and a stand-in for the embedding model.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import gzip
import hashlib
import importlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("chromadb")

DIM = 768
LIBRARIES = {
    "philosophy": "PhilosophyStore",
    "episteme": "EpistemeStore",
    "experiential": "ExperientialStore",
    "aesthetics": "AestheticStore",
    "tensions": "TensionStore",
    "knowledge": "KnowledgeStore",
}


def _fake_embed(text: str) -> list[float]:
    """Texts that share words get similar vectors."""
    vector = [0.0] * DIM
    for word in text.lower().split():
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
    return vector if any(vector) else [1.0] + [0.0] * (DIM - 1)


@pytest.fixture
def workspace(tmp_path, monkeypatch) -> SimpleNamespace:
    """A private workspace: ledgers, databases and embeddings."""
    from app import paths
    from app.memory import chromadb_manager as manager

    monkeypatch.setattr(paths, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(paths, "CHROMA_DATA_ROOT", tmp_path)
    monkeypatch.setattr(manager, "PERSIST_DIR", tmp_path / "memory")
    monkeypatch.setattr(manager, "_client", None)
    for cache in ("_kb_clients", "_clients_by_path", "_collections", "_count_cache"):
        monkeypatch.setattr(manager, cache, {})
    monkeypatch.setattr(manager, "embed", _fake_embed)
    monkeypatch.setattr(manager, "get_embed_dim", lambda: DIM)

    def outage(_text: str) -> list[float]:
        raise RuntimeError("embedding model is down")

    return SimpleNamespace(
        root=tmp_path,
        manager=manager,
        break_embedding=lambda: monkeypatch.setattr(manager, "embed", outage),
    )


def _open(library: str, root: Path) -> Any:
    package = "knowledge_base" if library == "knowledge" else library
    module = importlib.import_module(f"app.{package}.vectorstore")
    return getattr(module, LIBRARIES[library])(persist_dir=root / library)


def _texts(store: Any) -> set[str]:
    return set(store._collection.get(include=["documents"])["documents"])


def _passages(workspace: SimpleNamespace, library: str) -> set[str]:
    if library != "fiction":
        return _texts(_open(library, workspace.root))
    from app.fiction_inspiration import _get_collection

    return set(_get_collection().get(include=["documents"])["documents"])


def _replayed(library: str, collection: str) -> set[str]:
    """Ids that a rebuild from the source ledger would bring back."""
    from app.memory.source_ledger import surviving_ids

    return set(surviving_ids(library, collection))


# ── Vectors of an unexpected length ──────────────────────────────────


@pytest.mark.parametrize("library", LIBRARIES)
def test_opening_a_library_with_other_vectors_keeps_it(workspace, caplog, library):
    first = _open(library, workspace.root)
    first._client.delete_collection(first._collection.name)
    old = first._client.get_or_create_collection(first._collection.name)
    old.add(ids=["a"], documents=["kept"], embeddings=[[0.1] * 384])

    with caplog.at_level(logging.ERROR):
        again = _open(library, workspace.root)

    assert _texts(again) == {"kept"}
    assert "dimension mismatch" in caplog.text


def test_main_memory_with_other_vectors_is_kept(workspace):
    manager = workspace.manager
    col = manager.get_client().get_or_create_collection("team_shared")
    col.add(ids=["a"], documents=["kept"], embeddings=[[0.1] * 384])

    assert manager.retrieve("team_shared", "anything") == []
    assert manager.retrieve_with_metadata("team_shared", "anything") == []
    with pytest.raises(Exception, match="dimension"):
        manager.store("team_shared", "new")

    assert manager.get_client().get_collection("team_shared").count() == 1


# ── Filters ──────────────────────────────────────────────────────────


def test_a_filter_is_never_dropped(workspace, monkeypatch):
    manager = workspace.manager
    manager.store("notes", "public text", {"scope": "public"})
    manager.store("notes", "private text", {"scope": "private"})

    assert manager.retrieve_filtered("notes", "text", {"scope": "public"}) == ["public text"]

    # A filter the database refuses must not turn into a search without one.
    assert manager.retrieve_filtered("notes", "text", {"scope": {"$nonsense": 1}}) == []


# ── Ids ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("library, add", [
    ("experiential", lambda s, text: s.add_entry(text, {"entry_type": "x"})),
    ("aesthetics", lambda s, text: s.add_pattern(text, {"pattern_type": "x"})),
    ("tensions", lambda s, text: s.add_tension(text, {"tension_type": "x"})),
])
def test_new_text_is_stored_after_a_deletion(workspace, library, add):
    """Numbering from count() gave new text the number of a stored one, and
    ChromaDB ignores an add of an existing id."""
    from app.memory.library_store import delete_passages

    store = _open(library, workspace.root)
    for text in ("one", "two", "three"):
        assert add(store, text)
    first = store._collection.get(where_document={"$contains": "one"})["ids"]
    delete_passages(library, store._collection, lambda: first)

    assert add(store, "four")

    assert _texts(store) == {"two", "three", "four"}


# ── Replacing ────────────────────────────────────────────────────────


@pytest.mark.parametrize("library", ["philosophy", "episteme"])
def test_replacing_a_text(workspace, library):
    store = _open(library, workspace.root)
    labels = {"source_file": "a.md"}
    store.replace_source("a.md", ["same", "old"], [labels, labels])
    store.replace_source("b.md", ["other"], [{"source_file": "b.md"}])

    store.replace_source("a.md", ["same", "new"], [labels, labels])

    assert _texts(store) == {"same", "new", "other"}
    assert _replayed(library, store._collection.name) == set(
        store._collection.get()["ids"])


@pytest.mark.parametrize("library", ["philosophy", "episteme"])
def test_a_failed_replacement_keeps_the_old_text(workspace, library):
    store = _open(library, workspace.root)
    labels = {"source_file": "a.md"}
    store.replace_source("a.md", ["old"], [labels])
    workspace.break_embedding()

    with pytest.raises(RuntimeError):
        store.replace_source("a.md", ["new"], [labels])

    assert _texts(store) == {"old"}


def _document(root: Path, name: str, topic: str) -> str:
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"The {topic} document says something about {topic}. " * 5)
    return str(path)


def test_replacing_a_document_in_the_knowledge_base(workspace):
    store = _open("knowledge", workspace.root)
    store.add_document(_document(workspace.root, "first.txt", "apples"))

    store.add_document(_document(workspace.root, "second.txt", "pears"),
                       replaces="first.txt")

    assert _texts(store) and all("pears" in text for text in _texts(store))


def test_a_document_that_cannot_be_embedded_replaces_nothing(workspace):
    store = _open("knowledge", workspace.root)
    path = _document(workspace.root, "first.txt", "apples")
    store.add_document(path)
    _document(workspace.root, "first.txt", "pears")
    workspace.break_embedding()

    try:
        result = store.add_document(path)
    except RuntimeError:
        pass
    else:
        assert not result.success

    assert _texts(store) and all("apples" in text for text in _texts(store))


def test_a_document_can_be_removed_by_its_file_name(workspace):
    store = _open("knowledge", workspace.root)
    store.add_document(_document(workspace.root, "first.txt", "apples"))

    assert store.remove_document("first.txt") > 0
    assert _texts(store) == set()


# ── Emptying and deleting ────────────────────────────────────────────


@pytest.mark.parametrize("library", LIBRARIES)
def test_an_emptied_library_stays_empty_after_a_rebuild(workspace, library):
    from app.memory.library_store import write_passages
    from app.memory.source_ledger import append_row

    store = _open(library, workspace.root)
    name = store._collection.name
    write_passages(library, store._collection, ["a"], ["text"], [{"k": "v"}])
    append_row(library, name, "only-in-ledger", "older text", {"k": "v"})

    if library == "knowledge":
        store.reset()
    else:
        store.reset_collection()

    assert store._collection.count() == 0
    assert _replayed(library, name) == set()


def test_a_settled_tension_keeps_its_other_labels(workspace):
    from app.memory.library_store import update_labels
    from app.memory.source_ledger import read_all

    store = _open("tensions", workspace.root)
    store.add_tension("speed against care", {
        "tension_type": "value", "resolution_status": "unresolved"}, "ten_1")

    [labels] = update_labels("tensions", store._collection, ["ten_1"],
                           {"resolution_status": "resolved"})

    assert labels["tension_type"] == "value"
    assert labels["resolution_status"] == "resolved"
    # A rebuild takes the labels of the last update as the complete set.
    assert list(read_all("tensions"))[-1].metadata == labels
    assert update_labels("tensions", store._collection, ["unknown"], {"a": 1}) == []


def test_a_search_sees_what_was_added_after_the_first_one(workspace):
    """Others fill collections without going through `store`."""
    manager = workspace.manager
    manager.store("team_shared", "one word")
    assert manager.retrieve("team_shared", "word", n=3) == ["one word"]

    manager.get_client().get_collection("team_shared").add(
        ids=["b", "c"], documents=["two word", "three word"],
        embeddings=[_fake_embed("two word"), _fake_embed("three word")])

    assert len(manager.retrieve("team_shared", "word", n=3)) == 3
    assert len(manager.retrieve_with_metadata("team_shared", "word", n=3)) == 3


@pytest.mark.parametrize("change", ["entry", "labels", "passage"])
def test_a_change_that_cannot_be_noted_is_not_made(workspace, monkeypatch, change):
    """The daily bootstrap leaves out what the ledger has a version of, so a
    rebuild would bring back the old one: a withdrawn lesson would be active."""
    from app.memory import library_store, source_ledger

    col = _open("philosophy", workspace.root)._collection
    library_store.put_entry("philosophy", col, "p1", "one text", {"status": "active"})
    withdraw = {
        "entry": lambda: library_store.put_entry(
            "philosophy", col, "p1", "one text", {"status": "archived"}),
        "labels": lambda: library_store.update_labels(
            "philosophy", col, ["p1"], {"status": "archived"}),
        "passage": lambda: library_store.write_passages(
            "philosophy", col, ["p1"], ["one text"], [{"status": "archived"}]),
    }[change]

    with monkeypatch.context() as full:
        full.setattr(source_ledger, "_safe_append", _disk_full)
        with pytest.raises(RuntimeError, match="ledger could not be written"):
            withdraw()
    assert col.get(ids=["p1"])["metadatas"] == [{"status": "active"}]

    withdraw()

    assert col.get(ids=["p1"])["metadatas"] == [{"status": "archived"}]
    assert source_ledger.noted_rows("philosophy", col.name)["p1"][1] == {"status": "archived"}


def test_of_several_changes_all_are_noted_or_none(workspace, monkeypatch):
    from app.memory import source_ledger
    from app.memory.library_store import update_labels, write_passages

    col = _open("philosophy", workspace.root)._collection
    write_passages("philosophy", col, ["p1", "p2"], ["one", "two"], [{"n": 1}, {"n": 1}])
    before, append, calls = source_ledger.noted_rows("philosophy", col.name), \
        source_ledger._safe_append, []

    def fail_the_second_time(*args: Any) -> None:
        calls.append(args)
        if len(calls) == 2:
            _disk_full()
        append(*args)

    monkeypatch.setattr(source_ledger, "_safe_append", fail_the_second_time)
    update_labels("philosophy", col, ["p1", "p2"], {"n": 2})
    with pytest.raises(RuntimeError):
        update_labels("philosophy", col, ["p1", "p2"], {"n": 3})

    noted = source_ledger.noted_rows("philosophy", col.name)
    assert [row[1] for row in before.values()] == [{"n": 1}] * 2
    assert [row[1] for row in noted.values()] == [{"n": 2}] * 2
    assert col.get()["metadatas"] == [{"n": 2}] * 2


def test_deletions_do_not_look_like_lost_data(workspace):
    from app.memory.library_store import delete_passages, write_passages
    from app.memory.source_ledger import check_drift

    store = _open("episteme", workspace.root)
    ids = [f"p{n}" for n in range(10)]
    write_passages("episteme", store._collection, ids, ids, [{"k": "v"}] * 10)
    delete_passages("episteme", store._collection, lambda: ids[:5])

    drift = check_drift("episteme")

    assert drift.ledger_rows == 5
    assert not drift.needs_replay


def test_emptying_the_knowledge_base_needs_the_phrase(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from app.api import kb

    def not_reached() -> None:
        raise AssertionError("the store was opened without confirmation")

    monkeypatch.setattr(kb, "_get_kb_store", not_reached)
    with pytest.raises(fastapi.HTTPException) as refused:
        asyncio.run(kb.kb_reset_endpoint())
    assert refused.value.status_code == 400
    with pytest.raises(fastapi.HTTPException):
        asyncio.run(kb.business_kb_reset("some-business", confirm="yes"))


def test_a_rebuilt_library_is_complete_and_searched_the_same_way(workspace):
    from app.memory.library_store import write_passages
    from app.memory.source_ledger import append_row, replay_kb

    store = _open("philosophy", workspace.root)
    name = store._collection.name
    write_passages("philosophy", store._collection, ["a"], ["virtue"], [{"k": "v"}])
    append_row("philosophy", name, "no-labels", "habit", {})
    store._client.delete_collection(name)

    result = replay_kb("philosophy")

    rebuilt = workspace.manager.get_kb_client("philosophy").get_collection(name)
    assert result.rows_upserted == 2 and rebuilt.count() == 2
    assert rebuilt.metadata == {"hnsw:space": "cosine"}


def test_a_memory_without_labels_is_stored(workspace):
    workspace.manager.store("team_shared", "no labels")
    assert workspace.manager.retrieve("team_shared", "labels") == ["no labels"]


NOTES = {"with labels": {"k": "v"}, "without labels": None}


def _notes(workspace: SimpleNamespace, name: str = "fiction_inspiration") -> Any:
    """A collection of the main memory that is searched by cosine, and has a
    memory without labels in it."""
    client = workspace.manager.get_client()
    client.get_or_create_collection(name, metadata={"hnsw:space": "cosine"})
    for text, labels in NOTES.items():
        workspace.manager.store(name, text, labels)
    return client


def _assert_notes(collection: Any) -> None:
    """All of them are there, and are searched by cosine."""
    found = collection.get(include=["documents", "metadatas"])
    assert dict(zip(found["documents"], found["metadatas"])) == NOTES
    assert collection.metadata["hnsw:space"] == "cosine"


def test_a_rebuilt_collection_is_what_it_was(workspace, monkeypatch):
    from app.memory import chromadb_rebuild as rebuild

    client = _notes(workspace)
    monkeypatch.setattr(rebuild, "_open_client", lambda _root: client)
    done = rebuild.rebuild(rebuild.RebuildPlan(
        kb="memory", collection="fiction_inspiration",
        workspace_root=workspace.root, dry_run=False))

    assert done.ok
    _assert_notes(client.get_collection("fiction_inspiration"))

    client.delete_collection("fiction_inspiration")
    done = rebuild.restore_from_snapshot(
        Path(done.snapshot_path), "memory", "fiction_inspiration", workspace.root)

    assert done.ok
    _assert_notes(client.get_collection("fiction_inspiration"))


def test_a_collection_from_the_disaster_backup_is_what_it_was(workspace):
    import chromadb
    from app.dr.export_kbs import _stream_chroma_jsonl
    from app.dr.import_kbs import _restore_chromadb_from_jsonl

    _notes(workspace)
    lines = list(_stream_chroma_jsonl(workspace.root / "memory", "fiction_inspiration"))
    restored = workspace.root / "restored" / "memory"

    assert _restore_chromadb_from_jsonl(restored, "fiction_inspiration", lines) == 2

    client = chromadb.PersistentClient(path=str(restored))
    _assert_notes(client.get_collection("fiction_inspiration"))


def _move(workspace: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, length: int,
          names: Sequence[str] = ("fiction_inspiration", "skill_records"),
          ) -> SimpleNamespace:
    """A planned move of collections to another embedding model."""
    from app.memory.embedding_migration import cutover, dual_write, plan, state

    names = list(names)
    planned = plan.MigrationPlan(
        plan_id="p", source=plan.EmbeddingModel("ollama", "old", DIM),
        target=plan.EmbeddingModel("ollama", "new", length),
        targets=[plan.MigrationTarget("chromadb", kb="memory", collection=name)
                 for name in names])
    phase = SimpleNamespace(phase=state.PHASE_BACKFILLING, counters=SimpleNamespace())
    monkeypatch.setattr(plan, "load_plan", lambda: planned)
    monkeypatch.setattr(state, "get_state", lambda: phase)
    for name in ("set_state", "transition", "increment_backfill"):
        monkeypatch.setattr(state, name, lambda *_a, **_k: None)
    for name in ("_emit_substrate_migration_event", "_publish_substrate_migration_to_gw",
                 "_claim_restart_after_cutover"):
        monkeypatch.setattr(cutover, name, lambda *_a: None)
    new_vector = [1.0] + [0.0] * (length - 1)
    monkeypatch.setattr(dual_write, "_embed_target", lambda *_a: new_vector)
    client = [_notes(workspace, name) for name in names][0]
    return SimpleNamespace(names=names, phase=phase, client=client, new_vector=new_vector)


@pytest.mark.parametrize("length", [4, DIM])
def test_a_move_to_another_embedding_model_goes_on_where_it_stopped(
        workspace, monkeypatch, length):
    from app.memory.embedding_migration import cutover, dual_write, state

    move = _move(workspace, monkeypatch, length)
    names, phase, client = move.names, move.phase, move.client

    assert dual_write.backfill_one_collection(names[0])["rows_written"] == 2
    phase.phase = state.PHASE_CUTOVER

    # Cut off after the first collection was archived and created anew.
    copy, copies = cutover._copy, []
    with monkeypatch.context() as cut_off:
        cut_off.setattr(cutover, "_copy", lambda source, destination: (
            copies.append(destination.name),
            copy(source, destination) if len(copies) == 1 else _disk_full()))
        assert not cutover.post_apply_hook().ok
    assert copies[1] == names[0]

    # The second collection is not ready.
    stopped = cutover.post_apply_hook()

    assert not stopped.ok and names[1] in stopped.error
    _assert_notes(client.get_collection(names[1]))

    phase.phase = state.PHASE_BACKFILLING
    assert dual_write.backfill_one_collection(names[1])["rows_written"] == 2
    phase.phase = state.PHASE_CUTOVER
    done = cutover.post_apply_hook()

    assert done.ok, done.error
    assert done.skipped_already_swapped == names[:1]
    for name in names:
        collection = client.get_collection(name)
        _assert_notes(collection)
        vectors = collection.get(include=["embeddings"])["embeddings"]
        assert [list(vector) for vector in vectors] == [move.new_vector] * 2
    archives = {collection.name for collection in client.list_collections()} - set(names)
    assert len(archives) == 2
    for name in archives:
        _assert_notes(client.get_collection(name))


@pytest.mark.parametrize("read_meanwhile", [False, True])
def test_a_move_cut_off_before_the_new_collection_keeps_how_it_is_searched(
        workspace, monkeypatch, read_meanwhile):
    """The memory of a single agent has no fixed name to know it by."""
    from app.memory.embedding_migration import cutover, dual_write, state

    move = _move(workspace, monkeypatch, DIM, ["scope_agent_researcher"])
    dual_write.backfill_one_collection("scope_agent_researcher")
    move.phase.phase = state.PHASE_CUTOVER
    delete = type(move.client).delete_collection

    def delete_and_stop(client: Any, name: str) -> None:
        delete(client, name)
        _disk_full()

    with monkeypatch.context() as cut_off:
        cut_off.setattr(type(move.client), "delete_collection", delete_and_stop)
        assert not cutover.post_apply_hook().ok
    assert "scope_agent_researcher" not in {
        collection.name for collection in move.client.list_collections()}
    if read_meanwhile:  # whoever looks for it makes an empty one
        move.client.get_or_create_collection("scope_agent_researcher")

    done = cutover.post_apply_hook()

    assert done.ok, done.error
    _assert_notes(move.client.get_collection("scope_agent_researcher"))


def test_a_second_move_does_not_take_the_archive_of_the_first(workspace, monkeypatch):
    from app.memory.embedding_migration import cutover, dual_write, state

    name = "scope_agent_researcher"
    move = _move(workspace, monkeypatch, DIM, [name])
    move.client.create_collection(
        f"{name}{cutover._ARCHIVE}20200101T000000Z", metadata={"moved_by": "earlier"})
    dual_write.backfill_one_collection(name)
    move.phase.phase = state.PHASE_CUTOVER

    done = cutover.post_apply_hook()

    assert done.ok, done.error
    _assert_notes(move.client.get_collection(name))


def test_a_second_move_at_the_same_time_is_refused(workspace, monkeypatch):
    """It would replace the finished collection with what is left of the copy."""
    from app.memory.embedding_migration import cutover, dual_write, state

    move = _move(workspace, monkeypatch, DIM)
    for name in move.names:
        dual_write.backfill_one_collection(name)
    move.phase.phase = state.PHASE_CUTOVER
    copy, second = cutover._copy, []

    def copy_while_another_starts(source: Any, destination: Any) -> int:
        monkeypatch.setattr(cutover, "_copy", copy)
        second.append(cutover.post_apply_hook())
        return copy(source, destination)

    monkeypatch.setattr(cutover, "_copy", copy_while_another_starts)
    first = cutover.post_apply_hook()

    assert first.ok, first.error
    assert not second[0].ok and "running" in second[0].error
    for name in move.names:
        _assert_notes(move.client.get_collection(name))


def _journal(text: str) -> None:
    from app.experiential.journal_writer import JournalWriter
    assert JournalWriter().write_custom_entry(text, "writer")


def _journal_upload(text: str) -> None:
    from app.experiential.api import upload_entry
    asyncio.run(upload_entry(text, "interaction_narrative", "user", "neutral"))


def _episode(text: str) -> str | None:
    from app.affect import episodes
    event = SimpleNamespace(ts="2026-12-27T10:00:00+00:00", valence=0.0, arousal=0.0,
                            controllability=0.0, attractor="calm", kind="shift", detail="")
    with pytest.MonkeyPatch.context() as model:
        model.setattr(episodes, "_generate_narrative", lambda _prompt: text)
        model.setattr(episodes, "_touch_last_flush", lambda: None)
        return episodes.synthesize_and_store(events=[event])


def _chapter(text: str) -> str | None:
    from app.affect.narrative import _store_chapter
    return _store_chapter({"narrative": text}, [])


def _pattern_upload(text: str) -> None:
    from app.aesthetics.api import upload_pattern
    asyncio.run(upload_pattern(text, None, "creative_solution", "general", 0.8, "user"))


def _tension_upload(text: str) -> None:
    from app.tensions.api import upload_tension
    asyncio.run(upload_tension(text, "its opposite", "unresolved_question", "", "user"))


def _tension_tool(text: str) -> None:
    from app.tensions.tools import RecordTensionTool
    assert "recorded" in RecordTensionTool()._run(text, "its opposite")


def _tension_detector(text: str) -> None:
    from app.tensions import detector
    assert detector.detect_and_store(text, "its opposite")


@pytest.mark.parametrize("library, write", [
    ("experiential", _journal), ("experiential", _journal_upload),
    ("aesthetics", _pattern_upload), ("tensions", _tension_upload),
    ("tensions", _tension_tool), ("tensions", _tension_detector),
])
def test_two_entries_of_the_same_second_are_both_kept(workspace, monkeypatch, library, write):
    if write.__name__.endswith("_upload"):
        pytest.importorskip("fastapi")
        api = importlib.import_module(f"app.{library}.api")
        monkeypatch.setattr(api, "_report_async", lambda: None)
    config = importlib.import_module(f"app.{library}.config")
    for folder in ("ENTRIES_DIR", "PATTERNS_DIR"):
        if hasattr(config, folder):
            monkeypatch.setattr(config, folder, str(workspace.root / "files"))
    if write is _tension_detector:
        from app.tensions import detector
        monkeypatch.setattr(detector, "detect_tension", lambda a, b, *_: {
            "tension_type": "unresolved_question", "pole_a": a, "pole_b": b,
            "source_a": "A", "source_b": "B"} | {"summary": a})
    store = _open(library, workspace.root)
    monkeypatch.setattr(
        importlib.import_module(f"app.{library}.vectorstore"), "get_store", lambda: store)

    for text in ("The first one", "The second one"):
        write(text)

    kept = " ".join(_texts(store))
    assert "The first one" in kept and "The second one" in kept


@pytest.mark.parametrize("write, module", [
    (_episode, "app.affect.episodes"), (_chapter, "app.affect.narrative")])
def test_an_entry_does_not_take_the_name_of_another(workspace, monkeypatch, write, module):
    """These writers name an entry by the second and save a file of that name.
    The second one is lost, but it is not reported as written, and the first
    one keeps its name and its file."""
    from app.experiential import config, vectorstore

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls(2026, 12, 27, 10, 0, 0, tzinfo=tz)

    folder = workspace.root / "files"
    monkeypatch.setattr(importlib.import_module(module), "datetime", Clock)
    monkeypatch.setattr(config, "ENTRIES_DIR", str(folder))
    store = _open("experiential", workspace.root)
    monkeypatch.setattr(vectorstore, "get_store", lambda: store)

    name = write("The first one")
    assert name and write("The second one") is None

    (kept,), (file,) = _texts(store), folder.glob("*.md")
    assert file.stem == name and store._collection.get()["ids"] == [name]
    assert "The first one" in kept and "The first one" in file.read_text()


def test_planting_the_tensions_again_leaves_a_resolved_one_resolved(workspace, monkeypatch):
    from app.memory.library_store import update_labels
    from app.memory.source_ledger import replay_kb
    from app.tensions import seed, vectorstore

    store = _open("tensions", workspace.root)
    monkeypatch.setattr(vectorstore, "get_store", lambda: store)
    monkeypatch.setattr(seed, "SEED_TENSIONS", seed.SEED_TENSIONS[:1])
    (name,) = [tension.tension_id for tension in seed.SEED_TENSIONS]
    assert seed.seed()["emitted"] == 1
    update_labels("tensions", store._collection, [name], {"resolution_status": "resolved"})

    assert seed.seed()["errors"] == 0
    replay_kb("tensions")

    (labels,) = store._collection.get(ids=[name])["metadatas"]
    assert labels["resolution_status"] == "resolved"


@pytest.mark.parametrize("name, module, constant", [
    ("literature_inspiration", "fiction_inspiration", "LITERATURE_COLLECTION_NAME"),
    ("fiction_inspiration", "fiction_inspiration", "FICTION_COLLECTION_NAME"),
    ("result_cache", "result_cache", "_COLLECTION_NAME"),
    ("skill_records", "self_improvement.integrator", "_RECORDS_COLLECTION"),
    ("team_shared", "", ""),
])
def test_rebuilt_main_memory_measures_distance_as_before(workspace, name, module, constant):
    """Otherwise the same search finds other memories, or none."""
    from app.memory.source_ledger import append_row, replay_kb

    if module:
        assert getattr(importlib.import_module(f"app.{module}"), constant) == name
    append_row("memory", name, "a", "a text", {"k": "v"})

    replay_kb("memory")

    space = (workspace.manager.get_client().get_collection(name).metadata or {}).get("hnsw:space")
    assert space == ("cosine" if module else None)


@pytest.mark.parametrize("by_platform", [True, False])
@pytest.mark.parametrize("way", ["replay", "snapshot", "import"])
def test_an_agents_own_memory_measures_distance_as_before(workspace, by_platform, way):
    """The memory platform creates it by cosine, the scoped memory does not.
    Its name does not say which of the two did."""
    from app.dr.import_kbs import _restore_chromadb_from_jsonl
    from app.memory import chromadb_rebuild as rebuild
    from app.memory.source_ledger import append_row, replay_kb

    name = "scope_agent_researcher"
    labels = {"memory_space": "operational.agent_private"} if by_platform else {"agent": "r"}
    row = {"id": "a", "document": "a text", "metadata": labels, "embedding": [0.1] * DIM}
    client = workspace.manager.get_client()
    if way == "replay":
        append_row("memory", name, "a", "a text", labels)
        replay_kb("memory")
    elif way == "snapshot":
        snapshot = workspace.root / "snapshot.jsonl.gz"
        with gzip.open(snapshot, "wt") as file:
            file.write(json.dumps(row) + "\n")
        assert rebuild.restore_from_snapshot(snapshot, "memory", name, workspace.root).ok
    else:
        restored = workspace.root / "restored" / "memory"
        assert _restore_chromadb_from_jsonl(restored, name, [json.dumps(row)]) == 1
        client = importlib.import_module("chromadb").PersistentClient(path=str(restored))

    space = (client.get_collection(name).metadata or {}).get("hnsw:space")
    assert space == ("cosine" if by_platform else None)


# ── Uploading fiction again ──────────────────────────────────────────


def test_a_new_version_of_a_book_leaves_nothing_of_the_old_one(workspace, upload):
    from app.api.fiction import save_book
    from app.fiction_inspiration import _get_collection

    col = _get_collection()
    # Stored before the ids were made from the text.
    col.add(ids=["0123456789abcdef"], documents=["an old part"],
            embeddings=[_fake_embed("old")], metadatas=[{"source_file": "book.md"}])
    save_book(_book("apples"), "book.md")
    save_book("The other book stays. " * 40, "other.md")

    save_book("A shorter version about pears. " * 40, "book.md")

    texts = {labels["source_file"]: text for text, labels in
             zip(*[col.get()[part] for part in ("documents", "metadatas")])}
    assert set(texts) == {"book.md", "other.md"} and "pears" in texts["book.md"]
    assert not any("apples" in text or "old part" in text
                   for text in col.get()["documents"])
    assert _replayed("memory", col.name) == set(col.get()["ids"])


def test_reading_an_unchanged_book_again_adds_nothing_to_the_ledger(
        workspace, fiction_folder):
    from app.api.fiction import save_book
    from app.fiction_inspiration import ingest_library
    from app.memory.source_ledger import count_rows

    folder = fiction_folder / "texts"
    save_book(_book("apples"), "book.md")
    rows = count_rows("memory")

    assert ingest_library(folder)["total_chunks"] == rows
    assert count_rows("memory") == rows

    (folder / "book.md").write_text("---\nauthor: Someone Else\n---\n" + _book("apples"))
    ingest_library(folder)
    assert count_rows("memory") == 2 * rows     # the new labels


@pytest.fixture
def fiction_folder(workspace, upload, monkeypatch) -> Path:
    """The folder of the fiction library, with the one for uploads in it."""
    import app.api.fiction as fiction

    folder = workspace.root / "fiction_library"
    monkeypatch.setattr(fiction, "FICTION_LIBRARY_DIR", folder)
    monkeypatch.setattr("app.fiction_inspiration.FICTION_LIBRARY_DIR", folder)
    monkeypatch.setattr(fiction, "FICTION_TEXTS_DIR", folder / "texts")
    return folder


def _books(workspace: SimpleNamespace) -> set[str]:
    """The names under which passages of fiction are stored."""
    from app.fiction_inspiration import _get_collection

    return {labels["source_file"] for labels in _get_collection().get()["metadatas"]}


def _one_passage(sentence: str) -> str:
    """The text of a short book, which is stored as one passage."""
    return " ".join([sentence] * 40)


def _store_as_before(name: str, title: str, text: str = "An old passage.") -> None:
    """A passage from before the folder of a book counted."""
    from app.fiction_inspiration import _get_collection
    from app.memory.library_store import write_passages

    write_passages(
        "memory", _get_collection(), [hashlib.sha256(title.encode()).hexdigest()[:16]],
        [text], [{"source_file": name, "book_title": title}])


def test_books_of_the_same_file_name_in_two_folders_are_two_books(workspace, fiction_folder):
    from app.api.fiction import remove_book, save_book
    from app.fiction_inspiration import ingest_library

    folder = fiction_folder
    save_book("The uploaded one. " * 40, "book.md")
    for author in ("a", "b"):
        (folder / author).mkdir()
        (folder / author / "book.md").write_text(f"The one of author {author}. " * 40)

    ingest_library(folder)
    assert _books(workspace) == {"book.md", "a/book.md", "b/book.md"}
    ingest_library(folder)
    assert _books(workspace) == {"book.md", "a/book.md", "b/book.md"}

    remove_book("a/book.md")

    assert _books(workspace) == {"book.md", "b/book.md"}
    assert not (folder / "a" / "book.md").exists()
    assert (folder / "texts" / "book.md").exists()


def test_a_book_in_a_folder_replaces_what_was_stored_without_it(workspace, fiction_folder):
    from app.api.fiction import save_book
    from app.fiction_inspiration import ingest_library

    save_book("Uploaded. " * 40, "both.md")
    (fiction_folder / "a").mkdir()
    for name in ("alone.md", "both.md"):
        (fiction_folder / "a" / name).write_text(_one_passage("In a folder."))
    _store_as_before("alone.md", "alone", _one_passage("In a folder."))
    assert _books(workspace) == {"alone.md", "both.md"}

    ingest_library(fiction_folder)

    assert _books(workspace) == {"a/alone.md", "a/both.md", "both.md"}


@pytest.mark.parametrize("read", ["a", "elsewhere"])
def test_reading_another_folder_keeps_the_books_of_the_library(
        workspace, fiction_folder, read):
    from app.api.fiction import save_book
    from app.fiction_inspiration import ingest_library

    save_book("Uploaded. " * 40, "book.md")
    folders = {"a": fiction_folder / "a", "b": fiction_folder / "b",
               "elsewhere": workspace.root / "elsewhere"}
    for name, folder in folders.items():
        (folder / "part").mkdir(parents=True)
        (folder / "part" / "book.md").write_text(f"In {name}. " * 40)
        (folder / "part" / "alone.md").write_text(_one_passage(f"In {name}."))
    _store_as_before("alone.md", "alone", _one_passage("In b."))

    ingest_library(folders[read])

    # A book that is not in the library is known by where it is.
    under = "a/part" if read == "a" else (folders[read] / "part").resolve()
    assert _books(workspace) == {
        "book.md", "alone.md", f"{under}/book.md", f"{under}/alone.md"}
    ingest_library(fiction_folder)
    assert {"book.md", "a/part/book.md", "b/part/book.md"} <= _books(workspace)
    assert "alone.md" not in _books(workspace)


@pytest.mark.parametrize("folder", ["elsewhere", "fiction_library/../elsewhere"])
def test_a_book_from_elsewhere_does_not_replace_one_of_its_name(
        workspace, fiction_folder, folder):
    from app.api.fiction import remove_book, save_book
    from app.fiction_inspiration import _get_collection, ingest_library

    save_book("Uploaded. " * 40, "book.md")
    save_book("Its file was moved. " * 40, "moved.md")
    (fiction_folder / "texts" / "moved.md").unlink()
    (workspace.root / "elsewhere").mkdir()
    for name in ("book.md", "moved.md"):
        (workspace.root / "elsewhere" / name).write_text("From elsewhere. " * 40)

    ingest_library(workspace.root / folder)

    assert {"book.md", "moved.md"} < _books(workspace)

    stored = " ".join(_get_collection().get()["documents"])
    assert "Uploaded." in stored and "From elsewhere." in stored
    remove_book("book.md")
    assert "Uploaded." not in " ".join(_get_collection().get()["documents"])
    assert (workspace.root / "elsewhere" / "book.md").exists()


@pytest.mark.parametrize("name", [
    "book.md", "./book.md", "texts/book.md", "a/book.md", "./a/book.md",
    "a/../texts/book.md", "link/book.md", "{library}/a/book.md",
])
def test_a_book_goes_together_with_its_file(workspace, fiction_folder, name):
    from app.api.fiction import remove_book, save_book
    from app.fiction_inspiration import ingest_library

    save_book("Uploaded. " * 40, "book.md")
    (fiction_folder / "a").mkdir()
    (fiction_folder / "a" / "book.md").write_text("In a folder. " * 40)
    (fiction_folder / "link").symlink_to(fiction_folder / "a")
    ingest_library(fiction_folder)
    files = {"book.md": fiction_folder / "texts" / "book.md",
             "a/book.md": fiction_folder / "a" / "book.md"}
    assert _books(workspace) == set(files)

    save_book("Uploaded again. " * 40, "book.md", replaces="texts/book.md")
    assert _books(workspace) == set(files)
    assert remove_book(name.format(library=fiction_folder)) > 0

    assert len(_books(workspace)) == 1
    assert {book for book, file in files.items() if file.exists()} == _books(workspace)


def test_only_the_book_that_failed_is_left_out_for_a_while(workspace, fiction_folder, monkeypatch):
    import app.fiction_inspiration as fiction

    for author in ("a", "b"):
        (fiction_folder / author).mkdir(parents=True)
        (fiction_folder / author / "book.md").write_text("A book. " * 40)
    ingest_book = fiction.ingest_book
    _store_as_before("book.md", "book")

    def fail_for_a(path: Path, **options: Any) -> dict:
        if path.parent.name == "a":
            raise RuntimeError("cannot be read")
        return ingest_book(path, **options)

    monkeypatch.setattr(fiction, "ingest_book", fail_for_a)
    fiction.ingest_library(fiction_folder)

    # What is stored as book.md can be the only copy of the one that failed.
    assert _books(workspace) == {"b/book.md", "book.md"}
    assert set(fiction._load_skip_list(fiction_folder)) == {"./a/book.md"}


@pytest.mark.parametrize("again", ["read", "upload"])
def test_what_is_stored_of_a_book_that_failed_outlives_its_namesake(
        workspace, fiction_folder, monkeypatch, again):
    """Before the folders counted, both were stored as book.md. With the same
    title nothing says which of the two a passage is from."""
    import app.fiction_inspiration as fiction
    from app.api.fiction import save_book

    save_book("Uploaded. " * 40, "book.md")
    (fiction_folder / "a").mkdir()
    only_copy = _one_passage("In a folder.")
    (fiction_folder / "a" / "book.md").write_text(only_copy)
    col = fiction._get_collection()
    _store_as_before("book.md", "book", only_copy)
    ingest_book = fiction.ingest_book

    def fail_for_a(path: Path, **options: Any) -> dict:
        if path.parent.name == "a":
            raise RuntimeError("cannot be read")
        return ingest_book(path, **options)

    with monkeypatch.context() as broken:
        broken.setattr(fiction, "ingest_book", fail_for_a)
        fiction.ingest_library(fiction_folder)
    assert _books(workspace) == {"book.md"}
    if again == "upload":
        save_book("Uploaded again. " * 40, "book.md")
    texts = col.get()["documents"]
    assert only_copy in texts
    # What was stored since then says whose it is.
    assert len(texts) == 2 and any(
        text.startswith("Uploaded again." if again == "upload" else "Uploaded.")
        for text in texts)

    (fiction_folder / fiction._SKIP_LIST_FILENAME).unlink()
    fiction.ingest_library(fiction_folder)

    assert _books(workspace) == {"book.md", "a/book.md"}
    assert col.get()["documents"].count(only_copy) == 1


def _namesakes(folder: Path) -> tuple[Any, str]:
    """Two books of one file name, and a passage of the one in a folder that
    was stored before the folders counted."""
    import app.fiction_inspiration as fiction
    from app.api.fiction import save_book

    save_book("Uploaded. " * 40, "book.md")
    (folder / "a").mkdir()
    text = "\n\n".join(f"In a folder, part {n}. " + "And so on. " * 200 for n in range(160))
    (folder / "a" / "book.md").write_text(text)
    passage = fiction._chunk_fiction(text)[0]["text"]
    _store_as_before("book.md", "book", passage)
    return fiction._get_collection(), passage


@pytest.mark.parametrize("before", [False, True])
def test_a_book_whose_file_is_gone_stays_until_it_is_deleted(
        workspace, fiction_folder, before):
    from app.api.fiction import remove_book, save_book
    from app.fiction_inspiration import _get_collection, ingest_library

    if before:
        _store_as_before("book.md", "Its Own Title", "Uploaded.")
    else:
        save_book("Uploaded. " * 40, "book.md")
        (fiction_folder / "texts" / "book.md").unlink()
    (fiction_folder / "a").mkdir(parents=True)
    (fiction_folder / "a" / "book.md").write_text(_one_passage("In a folder."))
    _store_as_before("book.md", "book", _one_passage("In a folder."))

    ingest_library(fiction_folder)

    texts = _get_collection().get()["documents"]
    assert any(text.startswith("Uploaded.") for text in texts)
    assert texts.count(_one_passage("In a folder.")) == 1
    assert _replayed("memory", _get_collection().name) == set(_get_collection().get()["ids"])

    remove_book("book.md")

    assert _books(workspace) == {"a/book.md"}


def test_a_title_does_not_say_that_an_old_passage_is_stored_again(workspace, fiction_folder):
    """The book it is of can have the same file name and title, and be gone."""
    from app.fiction_inspiration import _get_collection, ingest_library

    (fiction_folder / "a").mkdir(parents=True)
    (fiction_folder / "a" / "book.md").write_text(_one_passage("In a folder."))
    _store_as_before("book.md", "book", "All there is of the other book.")

    ingest_library(fiction_folder)

    assert set(_get_collection().get()["documents"]) == {
        "All there is of the other book.", _one_passage("In a folder.")}


@pytest.mark.parametrize("change", ["delete", "upload"])
@pytest.mark.parametrize("title", ["The Other", "1984"])
def test_old_passages_of_a_namesake_stay(workspace, fiction_folder, change, title):
    from app.api.fiction import remove_book, save_book
    from app.fiction_inspiration import _get_collection

    (fiction_folder / "a").mkdir(parents=True)
    (fiction_folder / "a" / "book.md").write_text(f"---\ntitle: {title}\n---\nWords.")
    _store_as_before("book.md", title, "Of the other.")
    _store_as_before("book.md", "The Uploaded", "Of the uploaded.")

    if change == "delete":
        remove_book("book.md")
    else:
        save_book("Uploaded again. " * 40, "book.md")

    texts = " ".join(_get_collection().get()["documents"])
    assert "Of the other." in texts
    # With a title that is a number the file cannot be taken in, nor compared.
    assert ("Of the uploaded." in texts) == (title == "1984")


@pytest.mark.parametrize("title", ["The Uploaded", "The Other"])
def test_a_passage_that_two_books_share_stays_with_the_other_one(
        workspace, fiction_folder, title):
    """Both books quote it. The one in the folder is left out after a failure,
    so that this passage is all there is of it."""
    import app.fiction_inspiration as fiction
    from app.api.fiction import save_book

    shared = _one_passage("A verse that both of them quote.")
    (fiction_folder / "a").mkdir(parents=True)
    (fiction_folder / "a" / "book.md").write_text(f"---\ntitle: The Other\n---\n{shared}")
    _store_as_before("book.md", "The Other", shared)
    [old] = fiction._get_collection().get()["ids"]

    save_book(f"---\ntitle: {title}\n---\n{shared}", "book.md")

    rows = fiction._get_collection().get()
    assert old in rows["ids"]
    assert rows["documents"].count(shared) == 2

    fiction.ingest_book(fiction_folder / "a" / "book.md", source_file="a/book.md")

    # With one title nothing says which of the two it is of.
    assert (old in fiction._get_collection().get()["ids"]) == (title == "The Other")
    assert _books(workspace) == {"book.md", "a/book.md"}


def test_a_half_stored_book_does_not_cost_what_was_stored_before(
        workspace, fiction_folder, monkeypatch):
    import app.fiction_inspiration as fiction
    from app.api.fiction import save_book
    from app.memory import library_store

    col, passage = _namesakes(fiction_folder)
    upsert, calls = type(col).upsert, []

    def fail_the_second_time(self: Any, **rows: Any) -> None:
        calls.append(rows)
        if len(calls) == 2:
            _disk_full()
        upsert(self, **rows)

    with monkeypatch.context() as broken:      # as if the process had ended there
        broken.setattr(type(col), "upsert", fail_the_second_time)
        broken.setattr(library_store, "_take_back", lambda *_: None)
        fiction.ingest_library(fiction_folder)
    parts = len(fiction._chunk_fiction((fiction_folder / "a" / "book.md").read_text()))
    assert 0 < len(col.get(where={"source_file": "a/book.md"})["ids"]) < parts

    save_book("Uploaded again. " * 40, "book.md")

    assert col.get()["documents"].count(passage) == 2

    (fiction_folder / fiction._SKIP_LIST_FILENAME).unlink()
    fiction.ingest_library(fiction_folder)

    assert col.get()["documents"].count(passage) == 1
    assert _books(workspace) == {"book.md", "a/book.md"}


def test_deleting_a_book_leaves_what_can_be_of_its_namesake(workspace, fiction_folder):
    import app.fiction_inspiration as fiction
    from app.api.fiction import remove_book

    col, passage = _namesakes(fiction_folder)

    assert remove_book("book.md") == 1

    assert col.get()["documents"] == [passage]
    assert not (fiction_folder / "texts" / "book.md").exists()

    fiction.ingest_library(fiction_folder)

    assert _books(workspace) == {"a/book.md"}


def test_a_book_that_failed_before_the_folders_counted_is_still_left_out(
        workspace, fiction_folder):
    import app.fiction_inspiration as fiction

    for name in ("a/failed.md", "both.md", "a/both.md", "a/good.md"):
        (fiction_folder / name).parent.mkdir(parents=True, exist_ok=True)
        (fiction_folder / name).write_text("A book. " * 40)
    marks = {"failed.md": time.time(), "both.md": time.time()}
    fiction._save_skip_list(fiction_folder, marks)

    # The mark does not say which of the two it is of, so both wait.
    for _ in range(2):
        fiction.ingest_library(fiction_folder)
        assert _books(workspace) == {"a/good.md"}
        assert fiction._load_skip_list(fiction_folder) == marks

    week_ago = time.time() - 8 * 86400
    fiction._save_skip_list(fiction_folder, dict.fromkeys(marks, week_ago))
    fiction.ingest_library(fiction_folder)
    assert _books(workspace) == {"a/good.md", "a/failed.md", "both.md", "a/both.md"}


def test_two_books_with_one_title_are_listed_as_two(workspace, fiction_folder, monkeypatch):
    from app.fiction_inspiration import ingest_library, list_fiction_catalog
    from app.firebase import publish

    for name, author in (("one.md", "Writer One"), ("two.md", "Writer Two")):
        fiction_folder.mkdir(exist_ok=True)
        (fiction_folder / name).write_text(
            f"---\ntitle: The Title\nauthor: {author}\n---\n" + "Words. " * 40)
    ingest_library(fiction_folder)
    reported: dict = {}
    db = SimpleNamespace(collection=lambda _: SimpleNamespace(
        document=lambda _: SimpleNamespace(set=reported.update)))
    monkeypatch.setattr(publish, "_get_db", lambda: db)

    publish.report_fiction_library()

    assert {(book["filename"], book["author"]) for book in reported["books"]} == {
        ("one.md", "Writer One"), ("two.md", "Writer Two")}
    catalog = list_fiction_catalog()
    assert "Books: 2" in catalog
    assert "Writer One" in catalog and "Writer Two" in catalog


def test_a_book_that_waits_for_its_turn_is_not_marked_as_failed(workspace, fiction_folder):
    import app.fiction_inspiration as fiction
    from app.memory.library_store import text_turn

    fiction_folder.mkdir()
    (fiction_folder / "book.md").write_text("A book. " * 40)
    reading = threading.Thread(target=fiction.ingest_library, args=(fiction_folder,))
    with text_turn("fiction"):
        reading.start()
        reading.join(timeout=0.3)
        assert reading.is_alive()
        waiting = fiction._load_skip_list(fiction_folder)
    reading.join(timeout=10)

    assert waiting == {}
    assert _books(workspace) == {"book.md"}


def test_a_pass_that_ends_keeps_the_mark_another_has_just_made(
        workspace, fiction_folder, monkeypatch):
    """It has to be on disk in case the program is killed at that book."""
    import app.fiction_inspiration as fiction
    from app.memory import library_store

    fiction_folder.mkdir()
    for name in ("one.md", "two.md"):
        (fiction_folder / name).write_text("A book. " * 40)
    text_turn = library_store.text_turn

    @contextlib.contextmanager
    def turn_that_another_takes_next(library: str) -> Iterator[None]:
        with text_turn(library):
            yield
        fiction._save_skip_list(fiction_folder, {
            **fiction._load_skip_list(fiction_folder), "./one.md": time.time()})

    monkeypatch.setattr(library_store, "text_turn", turn_that_another_takes_next)
    fiction.ingest_library(fiction_folder)

    assert set(fiction._load_skip_list(fiction_folder)) == {"./one.md"}


def test_a_book_name_cannot_lead_out_of_the_library(workspace, fiction_folder):
    from app.api.fiction import remove_book

    outside = fiction_folder.parent / "notes.md"
    outside.write_text("mine")

    fiction_folder.mkdir(exist_ok=True)
    (fiction_folder / "elsewhere").symlink_to(fiction_folder.parent)

    remove_book("../notes.md")
    remove_book("elsewhere/notes.md")
    remove_book(str(outside))

    assert outside.read_text() == "mine"


def test_removing_a_book_that_is_a_link_leaves_the_book_it_leads_to(
        workspace, fiction_folder):
    from app.api.fiction import remove_book

    for author in ("a", "b"):
        (fiction_folder / author).mkdir(parents=True, exist_ok=True)
    book, link = (fiction_folder / author / "book.md" for author in ("a", "b"))
    book.write_text("A book.")
    link.symlink_to(book)

    remove_book("b/book.md")

    assert book.read_text() == "A book."
    assert not link.is_symlink()


# ── Searching ────────────────────────────────────────────────────────


def test_shared_search_looks_in_the_right_library(workspace, monkeypatch):
    import app.philosophy.vectorstore as philosophy
    from app.retrieval.orchestrator import RetrievalOrchestrator

    store = _open("philosophy", workspace.root)
    monkeypatch.setattr(philosophy, "_store", store)
    store.replace_source("stoic.md", ["virtue is enough"], [
        {"source_file": "stoic.md", "tradition": "stoic"}])
    store.replace_source("other.md", ["virtue is habit"], [
        {"source_file": "other.md", "tradition": "aristotelian"}])

    hits = RetrievalOrchestrator._retrieve_one(
        "virtue is", store._collection.name, 5, {"tradition": "stoic"}, 0.0)

    assert [hit["text"] for hit in hits] == ["virtue is enough"]
    # It used to create an empty namesake in the main store and search that.
    names = {c.name for c in workspace.manager.get_client().list_collections()}
    assert store._collection.name not in names


@pytest.mark.parametrize("collection", ["enterprise_knowledge", "biz_kb_acme"])
def test_shared_search_finds_the_knowledge_library(workspace, monkeypatch, collection):
    from app.knowledge_base.vectorstore import KnowledgeStore
    from app.memory import library_store
    from app.retrieval.orchestrator import RetrievalOrchestrator

    folder = workspace.root / "knowledge"
    monkeypatch.setattr(
        KnowledgeStore.__init__, "__defaults__",
        (folder, *KnowledgeStore.__init__.__defaults__[1:]))
    store = KnowledgeStore(collection_name=collection)
    library_store.write_passages(
        "knowledge", store._collection, ["p1", "p2"],
        ["refund within a week", "refund within a year"],
        [{"category": "policy"}, {"category": "old"}])

    hits = RetrievalOrchestrator._retrieve_one(
        "refund within", collection, 5, {"category": "policy"}, 0.0)

    assert [hit["text"] for hit in hits] == ["refund within a week"]


def test_every_library_is_found_by_its_collection_name():
    from app.companion.workspace_kb import DEFAULT_KB_COLLECTIONS

    known = {
        importlib.import_module(f"app.{library}.config").COLLECTION_NAME
        for library in LIBRARIES if library != "knowledge"
    }
    assert set(DEFAULT_KB_COLLECTIONS) <= known


@pytest.mark.parametrize("library", ["aesthetics", "tensions"])
def test_a_library_leaves_out_what_waits_for_approval(workspace, library):
    from app.memory import library_store
    from app.retrieval.orchestrator import RetrievalOrchestrator

    store = _open(library, workspace.root)
    library_store.write_passages(library, store._collection, ["p1", "p2"], [
        "a pattern about refunds", "a new lesson about refunds"],
        [{"resolution_status": "unresolved"}, {
            "resolution_status": "unresolved", "status": "shadow",
            "transfer_scope": "shadow"}])

    [hit] = store.query("about refunds", 10, {"resolution_status": "unresolved"})
    assert hit["text"] == "a pattern about refunds"
    # Whether a lesson is new is judged by all there are.
    assert len(store.search_all("about refunds", 10)) == 2
    with pytest.MonkeyPatch.context() as opened:
        opened.setattr(library_store, "store_for_collection", lambda _name: store)
        assert len(RetrievalOrchestrator().retrieve(
            "about refunds", [store._collection.name], top_k=10)) == 2


def test_the_commander_is_told_only_lessons_that_may_be_used(workspace, monkeypatch):
    from app.agents.commander import context
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    def save(name: str, status: str, **provenance: str) -> None:
        assert integrator.update_record(SkillRecord(
            id=name, topic=f"{name} refund steps", content_markdown=f"{name} refund steps",
            kb="episteme", status=status, provenance=provenance))

    for n in range(9):      # more than are asked for
        save(f"elsewhere{n}", "active", transfer_scope="project_local",
             project_origin="tickets")
        save(f"withdrawn{n}", "archived")
    save("waiting", "shadow", transfer_scope="shadow")
    save("usable", "active")

    # The stand-in for the embedding model finds nothing close.
    monkeypatch.setattr(context, "_SKILL_DISTANCE_CEILING", 2)
    told = context._load_relevant_skills("refund steps for a customer", n=3)

    assert "usable refund steps" in told
    assert not any(word in told for word in ("elsewhere", "withdrawn", "waiting"))


@pytest.mark.parametrize("library", ["episteme", "experiential"])
def test_the_companion_does_not_see_what_waits_for_approval(workspace, library, monkeypatch):
    from app.companion.workspace_kb import _kb_v2_snippets
    from app.memory import library_store
    from app.retrieval.orchestrator import RetrievalOrchestrator
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord
    from app.trajectory.context_builder import compose_trajectory_hint_block

    passages = {
        "a text about refunds": {"title": "Refunds"},
        "a lesson about refunds": {"status": "active", "skill_record_id": "p1"},
        "a new lesson about refunds": {"status": "shadow", "transfer_scope": "shadow"},
        "a lesson about refunds of another project": {
            "status": "active", "transfer_scope": "project_local", "project_origin": "tickets"},
        "a lesson about refunds for all": {
            "status": "active", "transfer_scope": "global_meta"},
        "an old lesson about refunds": {"status": "superseded"},
        "a withdrawn lesson about refunds": {"status": "archived"},
        # Only the index knows that a lesson was replaced since it was stored.
        "a replaced lesson about refunds": {"status": "active", "skill_record_id": "p7"},
        "a lesson about refunds the index has not": {
            "status": "active", "skill_record_id": "p8"},
    }
    for record_id, status in (("p1", "active"), ("p7", "superseded")):
        assert integrator.update_record(SkillRecord(
            id=record_id, topic="refunds", content_markdown="", kb=library, status=status))
    store = _open(library, workspace.root)
    monkeypatch.setattr(
        importlib.import_module(f"app.{library}.vectorstore"), "_store", store)
    library_store.write_passages(
        library, store._collection, [f"p{n}" for n in range(len(passages))],
        list(passages), list(passages.values()))

    found = {snippet.text for snippet in _kb_v2_snippets("a lesson about refunds", top_k=10)}

    assert found == {"a text about refunds", "a lesson about refunds"}

    # An agent, the dashboard and the tools ask the library itself.
    for search in (store.query, store.query_reranked):
        texts = {hit["text"] for hit in search("a lesson about refunds", 10)}
        assert texts == {"a text about refunds", "a lesson about refunds"}

    hints = compose_trajectory_hint_block("", "a lesson about refunds")
    assert "a lesson about refunds" in hints and "of another project" not in hints
    assert "for all" not in hints

    # What an agent is told before a task is asked for in this way.
    tips = RetrievalOrchestrator().retrieve_task_conditional(
        "a lesson about refunds", [store._collection.name], top_k=10,
        extra_where={"$and": [{"status": "active"}, {"skill_record_id": {"$ne": ""}}]})
    assert "a lesson about refunds" in {tip.text for tip in tips}
    assert "a replaced lesson about refunds" not in {tip.text for tip in tips}


def test_a_lesson_that_a_worker_has_replaced_is_not_current(workspace, monkeypatch):
    """Its new status can still be on the way to the index."""
    from app.memory import kb_proxy
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    def save(record_id: str, status: str) -> None:
        assert integrator.update_record(SkillRecord(
            id=record_id, topic="refunds", content_markdown="", kb="episteme",
            status=status))

    for record_id in ("r1", "r2"):
        save(record_id, "active")
    with monkeypatch.context() as worker:
        def no_answer(*_a: Any, **_k: Any) -> dict:
            raise OSError("no answer")

        worker.setattr(kb_proxy, "_internal_post", no_answer)
        worker.setattr(workspace.manager, "get_client",
                       lambda: kb_proxy._ProxyClient("memory"))
        save("r1", "superseded")
        for thread in threading.enumerate():
            if thread.name.startswith("kb-replay-"):
                thread.join(timeout=10)

    assert integrator.lesson_statuses(["r1", "r2", "r3"]) == {
        "r1": "superseded", "r2": "active"}


def test_a_waiting_write_does_not_bring_back_what_a_lesson_was(workspace):
    """The ledger can have an older status than the index: nothing noted the
    changes to the index there."""
    from app.memory import source_ledger as ledger
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    def save(record_id: str, status: str) -> None:
        assert integrator.update_record(SkillRecord(
            id=record_id, topic="refunds", content_markdown="", kb="episteme",
            status=status))

    save("r1", "active")
    save("r2", "active")
    save("r1", "superseded")
    # What the ledger has now is what a rebuild brings back.
    noted = ledger.noted_rows("memory", "skill_records")
    assert {name: labels["status"] for name, (_, labels) in noted.items()} == {
        "r1": "superseded", "r2": "active"}

    index = integrator._get_records_collection()
    index.update(ids=["r2"], metadatas=[{"status": "archived"}])   # not noted
    time.sleep(1.1)     # a write counts from a second before it
    with ledger.worker_write("memory"):
        ledger.append_row("memory", "another_collection", "x", "unrelated", {})

    assert integrator.lesson_statuses(["r1", "r2"]) == {
        "r1": "superseded", "r2": "archived"}


def test_cutting_a_research_text_does_not_repeat_its_end():
    from app.episteme.ingestion import chunk_text

    text = " ".join(f"word{n}" for n in range(3000))
    chunks = [chunk for chunk, _position in chunk_text(text)]

    assert len(chunks) > 1
    assert chunks[-1].split()[-1] == "word2999"
    assert not any(
        later in earlier
        for i, earlier in enumerate(chunks) for later in chunks[i + 1:]
    )


def test_an_argument_is_found_by_its_whole_passage():
    """Arguments are stored with the first part of a passage."""
    from app.philosophy.dialectics import CLAIM_CHARS, _node_id

    passage = "Virtue is the only good. " * 100
    assert len(passage) > CLAIM_CHARS
    assert _node_id(passage) == _node_id(passage[:CLAIM_CHARS])
    assert _node_id(passage) != _node_id("Pleasure is the only good. " * 100)


# ── Found by the review of this repair ───────────────────────────────


def test_two_uploads_of_one_text_at_the_same_time_leave_one_version(workspace, monkeypatch):
    """The slower upload must see what the faster one has stored meanwhile."""
    store = _open("philosophy", workspace.root)
    store.replace_source("a.md", ["first version"], [{"source_file": "a.md"}])

    def embed_while_another_upload_finishes(text: str) -> list[float]:
        monkeypatch.setattr(workspace.manager, "embed", _fake_embed)
        store.replace_source("a.md", ["second version"], [{"source_file": "a.md"}])
        return _fake_embed(text)

    monkeypatch.setattr(workspace.manager, "embed", embed_while_another_upload_finishes)
    store.replace_source("a.md", ["third version"], [{"source_file": "a.md"}])

    assert _texts(store) == {"third version"}


def test_only_one_change_at_a_time(workspace):
    """A change waits while another thread is in the middle of one."""
    from app.memory.library_store import library_lock

    store = _open("philosophy", workspace.root)
    writer = threading.Thread(target=store.replace_source, args=(
        "a.md", ["text"], [{"source_file": "a.md"}]))
    with library_lock("philosophy"):
        writer.start()
        writer.join(timeout=0.3)
        assert _texts(store) == set()
    writer.join(timeout=10)
    assert _texts(store) == {"text"}


@pytest.mark.parametrize("library", ["philosophy", "episteme"])
def test_removing_a_name_with_a_path_leaves_the_file_of_another_text(
        workspace, monkeypatch, library):
    ingestion = importlib.import_module(f"app.{library}.ingestion")
    store = _open(library, workspace.root)
    monkeypatch.setattr(ingestion, "get_store", lambda: store)
    monkeypatch.setattr(ingestion.config, "TEXTS_DIR", str(workspace.root / "texts"))
    ingestion.save_text("A text that is long enough. " * 40, "paper.md")
    file = workspace.root / "texts" / "paper.md"

    assert ingestion.remove_text("../paper.md") == 0
    assert file.exists() and _texts(store)

    assert ingestion.remove_text("paper.md")
    assert not file.exists() and not _texts(store)


def test_nothing_is_deleted_if_the_ledger_cannot_note_it(workspace, monkeypatch):
    from app.memory import source_ledger

    store = _open("episteme", workspace.root)
    store.replace_source("a.md", ["kept"], [{"source_file": "a.md"}])
    monkeypatch.setattr(source_ledger, "_safe_append", _disk_full)

    with pytest.raises(RuntimeError, match="nothing was deleted"):
        store.remove_by_source("a.md")
    with pytest.raises(RuntimeError, match="nothing was deleted"):
        store.reset_collection()

    assert _texts(store) == {"kept"}


def test_a_text_stored_again_after_a_failed_deletion_survives_a_rebuild(workspace, monkeypatch):
    store = _open("episteme", workspace.root)
    text = ("a.md", ["kept"], [{"source_file": "a.md"}])
    store.replace_source(*text)
    with monkeypatch.context() as broken:
        broken.setattr(type(store._collection), "delete", _disk_full)
        with pytest.raises(OSError):
            store.remove_by_source("a.md")

    store.replace_source(*text)

    assert _replayed("episteme", store._collection.name) == set(store._collection.get()["ids"])


def test_new_labels_the_ledger_could_not_note_are_noted_the_next_time(workspace, monkeypatch):
    from app.memory import source_ledger

    store = _open("episteme", workspace.root)
    store.replace_source("a.md", ["kept"], [{"source_file": "a.md", "author": "wrong"}])
    corrected = ("a.md", ["kept"], [{"source_file": "a.md", "author": "right"}])
    with monkeypatch.context() as broken:
        broken.setattr(source_ledger, "_safe_append", _disk_full)
        with pytest.raises(RuntimeError, match="nothing was changed"):
            store.replace_source(*corrected)

    store.replace_source(*corrected)

    assert source_ledger.surviving_ids(
        "episteme", store._collection.name, {"author": "right"})


def test_a_refused_deletion_leaves_no_trace_in_the_ledger(workspace, monkeypatch):
    """The next rebuild would delete the passages noted before the disk was full."""
    from app import safe_io

    store = _open("episteme", workspace.root)
    store.replace_source(
        "a.md", ["one", "two", "three"], [{"source_file": "a.md"}] * 3)
    before = _replayed("episteme", store._collection.name)
    assert len(before) == 3
    room, open_file = [1], Path.open

    def room_for_one_line(path: Path, lines: str) -> None:
        for line in lines.splitlines(keepends=True):
            if not room[0]:
                raise OSError("no space left on device")
            room[0] -= 1
            with open_file(path, "a") as ledger:
                ledger.write(line)

    def no_room(path: Path, mode: str = "r", *args: Any, **options: Any) -> Any:
        if mode == "a":
            raise OSError("no space left on device")
        return open_file(path, mode, *args, **options)

    with monkeypatch.context() as full:
        full.setattr(safe_io, "safe_append", room_for_one_line)
        full.setattr(Path, "open", no_room)
        with pytest.raises(RuntimeError, match="nothing was deleted"):
            store.remove_by_source("a.md")

    assert room == [0]
    assert _replayed("episteme", store._collection.name) == before


def test_a_text_missing_from_the_ledger_is_reported(workspace, monkeypatch, caplog):
    from app.memory import source_ledger

    monkeypatch.setattr(source_ledger, "_safe_append", _disk_full)
    _open("episteme", workspace.root).replace_source(
        "a.md", ["stored"], [{"source_file": "a.md"}])
    assert "1 of 1 episteme passages not in ledger" in caplog.text


def _disk_full(*_args: Any, **_kwargs: Any) -> None:
    raise OSError("no space left on device")


def test_a_name_that_several_documents_share_removes_none(workspace):
    from app.knowledge_base.vectorstore import SeveralDocuments

    store = _open("knowledge", workspace.root)
    first = _document(workspace.root / "one", "readme.txt", "apples")
    second = _document(workspace.root / "two", "readme.txt", "pears")
    upload = _document(workspace.root / "kb_upload_x", "readme.txt", "plums")
    store.add_document(first)
    store.add_document(second)
    before = _texts(store)

    with pytest.raises(SeveralDocuments, match="Name one by its path"):
        store.remove_document("readme.txt")
    with pytest.raises(SeveralDocuments):
        store.add_document(upload, replaces="readme.txt", uploaded=True)
    assert _texts(store) == before

    # Named by its path, that one goes and the other stays.
    store.add_document(upload, replaces=first, uploaded=True)
    assert {word for word in ("apples", "pears", "plums")
            if any(word in text for text in _texts(store))} == {"pears", "plums"}
    assert store.remove_document(second) > 0
    assert all("plums" in text for text in _texts(store))


def test_uploads_under_one_name_are_versions_of_one_document(workspace, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(workspace.root))
    store = _open("knowledge", workspace.root)
    # Stored before uploads were labelled: known by the folder mkdtemp makes.
    store.add_document(
        _document(workspace.root / "kb_upload_ab1_9xyz", "readme.txt", "apples"))
    store.add_document(
        _document(workspace.root / "second", "readme.txt", "pears"), uploaded=True)

    newest = _document(workspace.root / "third", "readme.txt", "plums")
    assert store.add_document(newest, replaces="readme.txt", uploaded=True).success

    assert all("plums" in text for text in _texts(store))


def test_a_document_can_be_named_by_its_path_and_its_file_name(workspace):
    store = _open("knowledge", workspace.root)
    path = _document(workspace.root / "one", "guide.txt", "apples")
    store.add_document(path)
    _document(workspace.root / "one", "guide.txt", "pears")

    assert store.add_document(path, replaces="guide.txt").success

    assert all("pears" in text for text in _texts(store))


@pytest.mark.parametrize("search", ["query", "query_reranked"])
def test_a_knowledge_library_of_another_length_finds_nothing_and_says_so(
        workspace, monkeypatch, caplog, search):
    store = _open("knowledge", workspace.root)
    store.add_document(_document(workspace.root / "one", "guide.txt", "apples"))
    before = _texts(store)
    monkeypatch.setattr(workspace.manager, "embed", lambda _text: [1.0] * 384)

    with caplog.at_level(logging.ERROR):
        assert getattr(store, search)("apples") == []

    assert "another length" in caplog.text
    assert _texts(store) == before


def test_a_knowledge_search_that_fails_otherwise_is_not_an_empty_answer(
        workspace, monkeypatch):
    store = _open("knowledge", workspace.root)
    store.add_document(_document(workspace.root / "one", "guide.txt", "apples"))
    workspace.break_embedding()

    with pytest.raises(RuntimeError, match="model is down"):
        store.query("apples")


def test_a_folder_that_is_called_like_an_upload_is_not_one(workspace, monkeypatch):
    from app.knowledge_base.vectorstore import SeveralDocuments

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(workspace.root / "tmp"))
    store = _open("knowledge", workspace.root)
    for folder, topic in (("kb_upload_2024", "apples"), ("kb_upload_archives", "pears")):
        store.add_document(_document(workspace.root / folder, "readme.txt", topic))
    before = _texts(store)

    with pytest.raises(SeveralDocuments):
        store.remove_document("readme.txt")

    assert _texts(store) == before


def test_a_new_version_does_not_overwrite_the_old_one_before_it_is_complete(
    workspace, monkeypatch,
):
    from app.memory import library_store

    store = _open("knowledge", workspace.root)
    path = _document(workspace.root, "guide.txt", "apples")
    store.add_document(path)
    before = _texts(store)
    _document(workspace.root, "guide.txt", "pears")

    # The first passage is stored, then the disk is full.
    noted = iter([None])
    monkeypatch.setattr(library_store, "_BATCH", 1)
    monkeypatch.setattr(
        library_store, "_note_added", lambda *_: next(noted, None) or _disk_full())
    with pytest.raises(OSError):
        store.add_document(path)

    assert before <= _texts(store)


def test_a_document_without_text_replaces_nothing(workspace):
    store = _open("knowledge", workspace.root)
    path = _document(workspace.root, "guide.txt", "apples")
    store.add_document(path)
    before = _texts(store)
    Path(path).write_text("too short")

    result = store.add_document(path)

    assert not result.success and "short" in result.error
    assert _texts(store) == before


@pytest.fixture
def upload(workspace, monkeypatch) -> Callable[..., Awaitable[dict]]:
    """Sends a text to the upload route of a library."""
    pytest.importorskip("fastapi")
    from app import fiction_inspiration
    from app.api import fiction, kb
    from app.episteme import api as episteme
    from app.philosophy import api as philosophy

    for route in (episteme, philosophy):
        library = route.__name__.split(".")[1]
        monkeypatch.setattr(route.config, "TEXTS_DIR", str(workspace.root / f"{library}_texts"))
        vectorstore = importlib.import_module(f"app.{library}.vectorstore")
        ingestion = importlib.import_module(f"app.{library}.ingestion")
        store = _open(library, workspace.root)
        for module in (vectorstore, ingestion):
            monkeypatch.setattr(module, "get_store", lambda store=store: store)
    monkeypatch.setattr(episteme, "_report_async", lambda: None)
    monkeypatch.setattr(philosophy, "_report_stats_async", lambda: None)
    knowledge = _open("knowledge", workspace.root)
    monkeypatch.setattr(kb, "_get_kb_store", lambda: knowledge)

    # Would ask a language model for the title and the author.
    monkeypatch.setattr(fiction_inspiration, "_enrich_metadata", lambda *_: {})
    monkeypatch.setattr(fiction_inspiration, "_report_fiction_status", lambda: None,
                        raising=False)
    monkeypatch.setattr(fiction, "FICTION_LIBRARY_DIR", workspace.root)
    monkeypatch.setattr(fiction, "FICTION_TEXTS_DIR", workspace.root / "fiction_texts")

    async def send(library: str, topic: str, overwrite: bool = False) -> dict:
        async def read() -> bytes:
            return (f"The {topic} text says something about {topic}. " * 40).encode()

        file = SimpleNamespace(filename="guide.md", read=read)
        if library == "episteme":
            return await episteme.upload_texts(
                [file], "Unknown", "unknown", "general", "theoretical", "", "", overwrite)
        if library == "philosophy":
            return await philosophy.upload_philosophy_text(file, "", "", "", "", overwrite)
        if library == "fiction":
            return await fiction.upload_fiction_text(file, "", "", "", overwrite)
        return await kb.kb_upload(file, "general", overwrite)

    return send


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction"])
def test_an_upload_that_is_not_stored_touches_no_file(workspace, upload, library):
    from fastapi import HTTPException

    file = workspace.root / f"{library}_texts" / "guide.md"
    asyncio.run(upload(library, "apples"))
    saved = file.read_text()
    assert "apples" in saved

    workspace.break_embedding()
    with pytest.raises(HTTPException):
        asyncio.run(upload(library, "pears", overwrite=True))

    assert file.read_text() == saved


def test_an_upload_does_not_replace_a_book_file_unasked(workspace, upload):
    from fastapi import HTTPException

    # Uploads from the queue used to go here, and this one was not taken in.
    old = workspace.root / "guide.md"
    old.write_text("The only copy.")

    with pytest.raises(HTTPException) as refused:
        asyncio.run(upload("fiction", "apples"))
    assert refused.value.status_code == 409
    assert old.read_text() == "The only copy."

    assert asyncio.run(upload("fiction", "apples", overwrite=True))["chunks_created"] == 1
    assert not old.exists()


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction"])
def test_a_text_whose_file_cannot_be_saved_replaces_nothing(
        workspace, upload, library, monkeypatch):
    """Otherwise the passages are of one version and the file is of another."""
    from fastapi import HTTPException

    file = workspace.root / f"{library}_texts" / "guide.md"
    asyncio.run(upload(library, "apples"))
    before = file.read_text(), _passages(workspace, library)

    def disk_full(path: Path, text: str, **_: Any) -> int:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as full, pytest.raises(HTTPException):
        full.setattr(Path, "write_text", disk_full)
        asyncio.run(upload(library, "pears", overwrite=True))

    assert (file.read_text(), _passages(workspace, library)) == before
    assert [f.name for f in file.parent.iterdir()] == ["guide.md"]


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction"])
def test_a_text_whose_file_cannot_be_replaced_replaces_nothing(
        workspace, upload, library, monkeypatch):
    """A file that is mounted on its own can be written to, but not replaced."""
    from fastapi import HTTPException

    file = workspace.root / f"{library}_texts" / "guide.md"
    asyncio.run(upload(library, "apples"))
    before = file.read_text(), _passages(workspace, library)
    replace = Path.replace

    def busy(source: Path, target: Path) -> Path:
        if Path(target) == file:
            raise OSError(16, "Device or resource busy")
        return replace(source, target)

    with monkeypatch.context() as mounted, pytest.raises(HTTPException):
        mounted.setattr(Path, "replace", busy)
        asyncio.run(upload(library, "pears", overwrite=True))

    assert (file.read_text(), _passages(workspace, library)) == before
    assert [f.name for f in file.parent.iterdir()] == ["guide.md"]


def test_a_first_upload_that_is_not_stored_leaves_no_file(workspace, upload):
    from fastapi import HTTPException

    workspace.break_embedding()
    for library in ("episteme", "philosophy", "fiction"):
        with pytest.raises(HTTPException):
            asyncio.run(upload(library, "apples"))
        assert list((workspace.root / f"{library}_texts").iterdir()) == []


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction", "knowledge"])
def test_of_two_first_uploads_under_one_name_the_second_is_refused(
        workspace, upload, library):
    """Otherwise the file of one could stand beside the passages of the other."""
    from fastapi import HTTPException

    async def both() -> list:
        return await asyncio.gather(
            upload(library, "apples"), upload(library, "pears"), return_exceptions=True)

    first, second = asyncio.run(both())

    assert first["chunks_created"] >= 1
    assert isinstance(second, HTTPException) and second.status_code == 409


def test_the_ledger_has_the_new_text_of_an_overwritten_passage(workspace):
    from app.memory.library_store import replace_passages
    from app.memory.source_ledger import read_all

    col = workspace.manager.get_client().get_or_create_collection("fiction_inspiration")
    for text in ("old text", "new text"):
        replace_passages("memory", col, list, ["p1"], [text], [{"source_file": "book.md"}])
    assert [row.text for row in read_all("memory")][-1] == "new text"


def test_the_rebuild_drill_counts_documents_not_ledger_rows(workspace):
    from app.memory.source_ledger import count_rows, count_surviving
    from app.resilience_drills.drills import embedding_rotation, source_ledger_replay

    store = _open("philosophy", workspace.root)
    for version in range(40):
        store.replace_source("a.md", [f"version {version}"], [{"source_file": "a.md"}])

    assert count_rows("philosophy") == 79
    assert count_surviving("philosophy") == 1
    assert count_surviving("philosophy", max_rows=1) == 1
    assert embedding_rotation._pick_kb() is None
    assert source_ledger_replay._run().status.value == "pass"

    store.reset_collection()
    assert source_ledger_replay._pick_kb() is None


def test_the_dashboard_reset_button_sends_the_phrase():
    from app.api.kb import RESET_PHRASE

    page = Path(__file__).resolve().parents[1] / "dashboard" / "public" / "index.html"
    button = page.read_text().split("window.resetKB")[1].split("\n};")[0]
    assert f'encodeURIComponent("{RESET_PHRASE}")' in button
    assert 'sendCmd("kb reset confirm")' in button


def test_a_text_without_labels_reaches_the_copy_for_a_new_model(workspace, monkeypatch):
    """While the embedding model is being changed, every text is stored twice."""
    from app.memory.embedding_migration import dual_write

    plan = SimpleNamespace(plan_id="p1", target=None, targets=[
        SimpleNamespace(kind="chromadb", collection="team_shared", kb="memory")])
    monkeypatch.setattr(dual_write.state_mod, "dual_write_enabled", lambda: True)
    monkeypatch.setattr(dual_write.state_mod, "increment_shadow_write", lambda _n: None)
    monkeypatch.setattr(dual_write.plan_mod, "load_plan", lambda: plan)
    monkeypatch.setattr(dual_write, "_embed_target", lambda *_: _fake_embed("a text"))

    dual_write.maybe_dual_write("team_shared", "1", "a text", None)

    copy = workspace.manager.get_kb_client("memory").get_collection(
        dual_write.shadow_collection_name("team_shared", "p1"))
    assert copy.get(ids=["1"])["documents"] == ["a text"]


# ── Uploads from the queue, and changes at the same time ─────────────


@pytest.fixture
def queue(workspace, upload, monkeypatch) -> Callable[..., dict]:
    """Lets the queue reader of a library handle one entry; returns the answer."""
    from app.firebase import listeners

    def handle(library: str, topic: str = "", **data: Any) -> dict:
        data.setdefault("filename", "guide.md")
        if topic:
            data["content"] = f"The {topic} text says something about {topic}. " * 40
        if library == "episteme":
            return listeners._process_episteme(data.get("action", "upload"), data)

        answer: dict = {}
        entry = SimpleNamespace(
            id="1", to_dict=lambda: data, reference=SimpleNamespace(update=answer.update))
        found = SimpleNamespace(get=lambda: [entry])
        found.where = found.limit = found.collection = lambda *_: found
        rounds = iter([False])      # one round, then stop
        name = {"philosophy": "phil", "fiction": "fiction", "knowledge": "kb"}[library]
        monkeypatch.setattr(listeners, "_get_db", lambda: found)
        monkeypatch.setattr(listeners, f"_{name}_poll_stop",
                            SimpleNamespace(wait=lambda _seconds: next(rounds, True)))
        monkeypatch.setattr(listeners, "threading", SimpleNamespace(
            Thread=lambda target, **_: SimpleNamespace(start=target)))
        getattr(listeners, f"start_{name}_queue_poller")()
        if answer["status"] != "done":
            raise RuntimeError(answer["error"])
        return answer

    return handle


@pytest.mark.parametrize("name", ["guide.md", "texts/guide.md"])
def test_a_book_and_its_file_are_removed_together_or_not_at_all(workspace, queue, name):
    from app.api.fiction import remove_book

    queue("fiction", "apples")

    removed = remove_book(name)

    assert bool(removed) != (workspace.root / "fiction_texts" / "guide.md").exists()


def test_a_queued_document_that_is_not_stored_is_not_reported_as_done(
        workspace, queue, monkeypatch):
    from app.knowledge_base.vectorstore import KnowledgeStore

    monkeypatch.setattr(
        KnowledgeStore.__init__, "__defaults__",
        (workspace.root / "knowledge", *KnowledgeStore.__init__.__defaults__[1:]))
    long, short = (base64.b64encode(text.encode()).decode()
                   for text in ("Refunds are paid within a week. " * 40, "Hi."))

    assert queue("knowledge", content_b64=long)["chunks_created"] >= 1
    with pytest.raises(RuntimeError, match="too short"):
        queue("knowledge", content_b64=short)


UPLOADED = ["episteme", "philosophy", "fiction"]


@pytest.mark.parametrize("library", UPLOADED)
def test_a_queued_upload_that_is_not_stored_touches_no_file(workspace, queue, library):
    file = workspace.root / f"{library}_texts" / "guide.md"
    assert queue(library, "apples")["chunks_created"] >= 1
    saved = file.read_text()
    assert "apples" in saved

    workspace.break_embedding()
    with pytest.raises(RuntimeError, match="embedding model is down"):
        queue(library, "pears")

    assert file.read_text() == saved


@pytest.mark.parametrize("library", UPLOADED)
def test_a_queued_text_waits_for_the_upload_before_it(workspace, upload, queue, library):
    """Otherwise the file of one could stand beside the passages of the other."""
    from app.memory.library_store import text_turn

    file = workspace.root / f"{library}_texts" / "guide.md"
    reader = threading.Thread(target=queue, args=(library, "pears"))
    with text_turn(library):
        reader.start()
        reader.join(timeout=0.3)
        assert reader.is_alive() and not file.exists()
    reader.join(timeout=10)
    assert "pears" in file.read_text()


def test_an_upload_waits_for_the_queue_and_can_be_cancelled(workspace, upload):
    from app.memory.library_store import text_turn

    async def give_up() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(upload("philosophy", "apples"), timeout=0.3)

    turn = text_turn("philosophy")
    with turn:
        asyncio.run(give_up())
    # The cancelled upload has not taken the turn after all.
    assert turn.acquire(timeout=1)
    turn.release()
    assert not (workspace.root / "philosophy_texts" / "guide.md").exists()


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction", "knowledge"])
def test_an_upload_under_way_keeps_its_turn_until_it_is_stored(
        workspace, upload, monkeypatch, library):
    """Its thread goes on after the request is cancelled."""
    from app.memory.library_store import text_turn

    storing, go_on = threading.Event(), threading.Event()

    def slow_embed(text: str) -> list[float]:
        storing.set()
        go_on.wait(timeout=10)
        return _fake_embed(text)

    for name in ("embed", "embed_batch"):
        if hasattr(workspace.manager, name):
            monkeypatch.setattr(workspace.manager, name, slow_embed)
    turn = text_turn(library)

    async def cancel_while_storing() -> None:
        request = asyncio.create_task(upload(library, "apples"))
        while not storing.is_set():
            await asyncio.sleep(0.01)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        try:
            assert not turn.acquire(blocking=False)
        finally:
            go_on.set()
        while not turn.acquire(blocking=False):
            await asyncio.sleep(0.01)
        turn.release()

    asyncio.run(asyncio.wait_for(cancel_while_storing(), timeout=10))


@pytest.mark.parametrize("library", ["episteme", "philosophy", "fiction", "knowledge"])
def test_an_upload_keeps_its_turn_while_the_program_shuts_down(
        workspace, upload, monkeypatch, library):
    """Another process could store a text of that name in between."""
    from app.memory.library_store import text_turn

    storing, shutting_down = threading.Event(), threading.Event()
    turn, free_while_storing = text_turn(library), []

    def slow_embed(text: str) -> list[float]:
        if not storing.is_set():
            storing.set()
            shutting_down.wait(timeout=10)
            free_while_storing.append(turn.acquire(timeout=0.3))
            if free_while_storing[0]:
                turn.release()
        return _fake_embed(text)

    for name in ("embed", "embed_batch"):
        if hasattr(workspace.manager, name):
            monkeypatch.setattr(workspace.manager, name, slow_embed)

    async def shut_down_while_storing() -> None:
        request = asyncio.create_task(upload(library, "apples"))
        while not storing.is_set():
            await asyncio.sleep(0.01)
        shutting_down.set()
        assert not request.done()

    asyncio.run(shut_down_while_storing())

    assert turn.acquire(timeout=10)
    turn.release()
    assert free_while_storing == [False]
    kept = [workspace.root / "knowledge"] if library == "knowledge" else [
        workspace.root / f"{library}_texts" / "guide.md"]
    assert all(place.exists() for place in kept)


@pytest.mark.parametrize("library", UPLOADED)
def test_a_text_deleted_through_the_queue_does_not_come_back(workspace, queue, library):
    from app.api.fiction import FICTION_LIBRARY_DIR

    queue(library, "apples")
    copy = FICTION_LIBRARY_DIR / "guide.md"     # where the queue used to put books
    copy.write_text("apples")

    assert queue(library, action="delete")["chunks_removed"] >= 1

    assert not (workspace.root / f"{library}_texts" / "guide.md").exists()
    assert library != "fiction" or not copy.exists()
    if library == "fiction":
        from app.fiction_inspiration import _get_collection
        assert _replayed("memory", _get_collection().name) == set()
    else:
        assert _replayed(library, _open(library, workspace.root)._collection.name) == set()


def test_a_worker_process_waits_for_the_turn_too(workspace, monkeypatch):
    """It reads the books in again, while the gateway takes uploads."""
    from app.memory import library_store

    here = library_store.text_turn("fiction")
    monkeypatch.setattr(library_store, "_TURNS", {})   # it has locks of its own
    there = library_store.text_turn("fiction")
    with here:
        assert not there.acquire(blocking=False)
        assert not there.acquire(timeout=0.1)
    with there:
        assert not here.acquire(blocking=False)
    with library_store.text_turn("philosophy"), here:
        pass


def test_without_the_lock_for_other_processes_nobody_gets_the_turn(workspace, monkeypatch):
    from app.memory import library_store
    from app.memory.source_ledger import ledger_path

    turn = library_store.text_turn("philosophy")
    blocked = ledger_path("memory").with_name(".philosophy.turn.lock")
    blocked.mkdir(parents=True)
    for _ in range(2):      # the first try gives back what it has taken
        with pytest.raises(OSError):
            turn.acquire(timeout=1)
    blocked.rmdir()
    with turn:
        pass

    def no_locks(*_: Any) -> None:
        raise OSError(errno.ENOTSUP, "this file system has no locks")

    monkeypatch.setattr(library_store.fcntl, "flock", no_locks)
    with turn:      # nor would it have them later
        assert not turn.acquire(blocking=False)


def test_without_the_lock_for_other_processes_no_library_is_changed(workspace, monkeypatch):
    """Two uploads of one text would otherwise keep both versions."""
    import fcntl
    from app.memory.library_store import delete_passages, write_passages
    from app.memory.source_ledger import bootstrap_kb, ledger_path

    col = _open("philosophy", workspace.root)._collection
    write_passages("philosophy", col, ["p1"], ["one"], [{"n": 1}])
    lock = ledger_path("philosophy").with_name(".library.lock")
    lock.unlink()
    lock.mkdir()

    for _ in range(2):      # the first try gives back what it has taken
        with pytest.raises(OSError):
            write_passages("philosophy", col, ["p2"], ["two"], [{"n": 2}])
        with pytest.raises(OSError):
            delete_passages("philosophy", col, lambda: ["p1"])
    assert col.get()["documents"] == ["one"]
    assert bootstrap_kb("philosophy")["error"]
    lock.rmdir()

    def no_locks(*_: Any) -> None:
        raise OSError(errno.ENOTSUP, "this file system has no locks")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    write_passages("philosophy", col, ["p2"], ["two"], [{"n": 2}])
    assert set(col.get()["documents"]) == {"one", "two"}


@pytest.mark.parametrize("library, route", [
    ("episteme", "app.episteme.api.reingest"),
    ("philosophy", "app.philosophy.api.reingest_all"),
    ("fiction", "app.api.fiction.reingest_fiction"),
])
def test_reading_folders_again_leaves_an_upload_the_thread_it_needs(
        workspace, upload, monkeypatch, library, route):
    from app import fiction_inspiration
    from app.memory.library_store import text_turn

    def ingest_library() -> dict:
        with text_turn("fiction"):
            return {"books_ingested": 0}

    monkeypatch.setattr(fiction_inspiration, "ingest_library", ingest_library)
    if library != "fiction":
        folder = workspace.root / f"{library}_texts"
        folder.mkdir()
        (folder / "a.md").write_text("A text. " * 40)
    module, name = route.rsplit(".", 1)
    read_again = getattr(importlib.import_module(module), name)

    async def go() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        turn = text_turn(library)
        turn.acquire()   # an upload has it
        try:
            waiting = [asyncio.create_task(read_again()) for _ in range(8)]
            await asyncio.sleep(0.2)
            await asyncio.wait_for(asyncio.to_thread(int), timeout=3)
        finally:
            turn.release()
        assert all(done["status"] == "ok" for done in await asyncio.gather(*waiting))

    asyncio.run(go())


@pytest.mark.parametrize("library", ["episteme", "philosophy"])
def test_reading_a_folder_again_skips_a_text_deleted_meanwhile(
        workspace, queue, library, monkeypatch, caplog):
    ingestion = importlib.import_module(f"app.{library}.ingestion")
    folder = workspace.root / f"{library}_texts"
    queue(library, "apples", filename="a.md")
    queue(library, "pears", filename="b.md")
    store = ingestion.get_store()
    replace = store.replace_source

    def replace_and_delete_the_other(name: str, **passages: Any) -> int:
        other = folder / ({"a.md", "b.md"} - {name}).pop()
        if other.exists():
            other.unlink()
            store.remove_by_source(other.name)
        return replace(name, **passages)

    monkeypatch.setattr(store, "replace_source", replace_and_delete_the_other)
    ingestion.ingest_directory(folder, store)

    assert "Failed" not in caplog.text
    left = [file.name for file in folder.iterdir()]
    assert len(left) == 1
    assert {labels["source_file"] for labels in
            store._collection.get()["metadatas"]} == set(left)


ADD_ONE = pytest.mark.parametrize("library, add", [
    ("experiential", lambda s: s.add_entry("kept", {"entry_type": "x"}, "one")),
    ("aesthetics", lambda s: s.add_pattern("kept", {"pattern_type": "x"}, "one")),
    ("tensions", lambda s: s.add_tension("kept", {"tension_type": "x"}, "one")),
])


@ADD_ONE
def test_an_entry_deleted_before_it_is_noted_stays_deleted(
        workspace, monkeypatch, library, add):
    from app.memory import source_ledger
    from app.memory.library_store import delete_passages

    store = _open(library, workspace.root)
    note = source_ledger.hook_collection_add
    deletion = threading.Thread(
        target=delete_passages, args=(library, store._collection, lambda: ["one"]))

    def delete_first(*row: Any) -> int:
        deletion.start()
        deletion.join(timeout=0.3)
        return note(*row)

    monkeypatch.setattr(source_ledger, "hook_collection_add", delete_first)
    assert add(store)
    deletion.join(timeout=10)

    assert _texts(store) == set()
    assert _replayed(library, store._collection.name) == set()


@ADD_ONE
def test_an_entry_added_again_after_a_deletion_that_failed_is_noted(
        workspace, monkeypatch, library, add):
    from app.memory.library_store import delete_passages

    store = _open(library, workspace.root)
    assert add(store)

    def fail(**_ids: Any) -> None:
        raise OSError("the database is locked")

    with monkeypatch.context() as broken:
        broken.setattr(store._collection, "delete", fail, raising=False)
        with pytest.raises(OSError):
            delete_passages(library, store._collection, lambda: ["one"])
    assert _texts(store) == {"kept"} and _replayed(library, store._collection.name) == set()

    assert add(store)
    assert _replayed(library, store._collection.name) == {"one"}


@pytest.mark.parametrize("library", ["episteme", "philosophy", "experiential"])
def test_an_added_text_does_not_take_the_name_of_another(workspace, library):
    store = _open(library, workspace.root)
    name = store._collection.name
    store.add_documents(["the first"], [{"n": 1}], ids=["one"])

    with pytest.raises(ValueError, match="one"):
        store.add_documents(["the second", "a new one"], [{"n": 2}, {"n": 3}],
                            ids=["one", "two"])
    assert _texts(store) == {"the first"} and _replayed(library, name) == {"one"}

    assert store.add_documents(["the first"], [{"n": 4}], ids=["one"]) == 1


@ADD_ONE
def test_an_entry_is_only_deleted_if_the_ledger_can_note_it(
        workspace, monkeypatch, library, add):
    fastapi = pytest.importorskip("fastapi")
    from app.firebase import listeners
    from app.memory import source_ledger

    store = _open(library, workspace.root)
    add(store)
    monkeypatch.setattr(
        importlib.import_module(f"app.{library}.vectorstore"), "get_store", lambda: store)
    delete = getattr(listeners, f"_process_{library}")
    field = {"experiential": "entry_id", "aesthetics": "pattern_id",
             "tensions": "tension_id"}[library]
    api = importlib.import_module(f"app.{library}.api")
    route = next(route.endpoint for route in getattr(api, f"{library}_router").routes
                 if "DELETE" in route.methods)

    with monkeypatch.context() as full:
        full.setattr(source_ledger, "_safe_append", _disk_full)
        with pytest.raises(RuntimeError, match="nothing was deleted"):
            delete("delete", {field: "one"})
        with pytest.raises(fastapi.HTTPException):
            asyncio.run(route("one"))
        assert _texts(store) == {"kept"}

    delete("delete", {field: "one"})
    assert _texts(store) == set()
    assert _replayed(library, store._collection.name) == set()


# ── A rebuild while the library is in use ────────────────────────────


def _replay_while(workspace: SimpleNamespace, monkeypatch: Any, change: Callable) -> Any:
    """Replays philosophy, and makes a change after its ledger was read."""
    from app.memory.source_ledger import replay_kb

    def embed_after_the_change(text: str) -> list[float]:
        monkeypatch.setattr(workspace.manager, "embed", _fake_embed)
        change()
        return _fake_embed(text)

    monkeypatch.setattr(workspace.manager, "embed", embed_after_the_change)
    return replay_kb("philosophy")


def test_a_rebuild_does_not_bring_back_what_is_deleted_meanwhile(workspace, monkeypatch):
    store = _open("philosophy", workspace.root)
    for name in ("a.md", "b.md"):
        store.replace_source(name, [f"text of {name}"], [{"source_file": name}])

    result = _replay_while(workspace, monkeypatch, lambda: store.remove_by_source("a.md"))

    assert _texts(store) == {"text of b.md"}
    assert result.ok and result.rows_upserted == 1


def test_a_rebuild_does_not_undo_a_change_made_meanwhile(workspace, monkeypatch):
    from app.memory.library_store import replace_passages

    store = _open("philosophy", workspace.root)

    def write(text: str) -> None:
        replace_passages("philosophy", store._collection, list, ["p1"], [text], [{"k": "v"}])

    write("old")
    _replay_while(workspace, monkeypatch, lambda: write("new"))

    assert _texts(store) == {"new"}


def _compact_here(_root: Path) -> None:
    from app.memory.source_ledger import compact_ledger

    assert compact_ledger("philosophy", force=True).ok


def _compact_in_another_process(root: Path) -> None:
    code = ("from pathlib import Path; from app import paths; "
            f"paths.WORKSPACE_ROOT = Path({str(root)!r}); "
            "from app.memory.source_ledger import compact_ledger; "
            "assert compact_ledger('philosophy', force=True).ok")
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30,
                   cwd=Path(__file__).parents[1], env=dict(os.environ))


@pytest.mark.parametrize("compact", [_compact_here, _compact_in_another_process])
def test_a_rebuild_starts_again_when_the_ledger_is_compacted(
        workspace, monkeypatch, compact):
    store = _open("philosophy", workspace.root)
    for name in ("a.md", "b.md"):
        store.replace_source(name, [f"text of {name}"], [{"source_file": name}])

    def delete_and_compact() -> None:
        store.remove_by_source("a.md")
        compact(workspace.root)

    result = _replay_while(workspace, monkeypatch, delete_and_compact)

    assert _texts(store) == {"text of b.md"}
    assert result.ok and result.rows_upserted == 1


def test_a_text_noted_twice_is_still_rebuilt(workspace, monkeypatch):
    """A worker process notes what it stores twice."""
    from app.memory.source_ledger import append_row

    store = _open("philosophy", workspace.root)
    name = store._collection.name
    append_row("philosophy", name, "p1", "one text", {"k": "v"})

    result = _replay_while(workspace, monkeypatch, lambda: append_row(
        "philosophy", name, "p1", "one text", {"k": "v"}))

    assert _texts(store) == {"one text"} and result.rows_upserted == 1


def _labels(store: Any) -> dict[str, dict]:
    found = store._collection.get(include=["metadatas"])
    return dict(zip(found["ids"], found["metadatas"]))


def test_what_a_worker_deletes_or_changes_reaches_the_library(workspace):
    """A worker process only writes to the ledger, and asks for a replay."""
    from app.memory import source_ledger as ledger
    from app.memory.library_store import write_passages

    store = _open("philosophy", workspace.root)
    name = store._collection.name
    write_passages("philosophy", store._collection, ["p1", "p2", "p3"],
                   ["one", "two", "three"], [{"n": 1}, {"n": 2}, {"n": 3}])
    before = list(ledger.read_all("philosophy"))[-1].ts
    ledger.append_delete("philosophy", name, "p1", ts=before + 1)
    ledger.append_update("philosophy", name, "p2", new_metadata={"n": 22}, ts=before + 1)

    # A full replay fills gaps only.
    ledger.replay_kb("philosophy")
    assert _labels(store)["p1"] == {"n": 1}

    result = ledger.replay_kb("philosophy", since_ts=before)

    assert _labels(store) == {"p2": {"n": 22}, "p3": {"n": 3}}
    assert (result.rows_upserted, result.rows_deleted) == (1, 1)


def test_what_is_stored_again_meanwhile_is_not_deleted(workspace, monkeypatch):
    from app.memory import source_ledger as ledger
    from app.memory.library_store import write_passages

    store = _open("philosophy", workspace.root)
    write_passages("philosophy", store._collection, ["p1"], ["one"], [{"n": 1}])
    before = list(ledger.read_all("philosophy"))[-1].ts
    ledger.append_delete("philosophy", store._collection.name, "p1", ts=before + 1)

    read_all = ledger.read_all

    def store_after_reading(kb: str) -> Any:
        rows = list(read_all(kb))
        monkeypatch.setattr(ledger, "read_all", read_all)
        ledger.append_row(kb, store._collection.name, "p1", "one", {"n": 1})
        return iter(rows)

    monkeypatch.setattr(ledger, "read_since", lambda kb, _ts: list(read_all(kb)))
    monkeypatch.setattr(ledger, "read_all", store_after_reading)

    assert ledger.replay_kb("philosophy", since_ts=before).rows_deleted == 0
    assert _texts(store) == {"one"}


@pytest.fixture
def worker(workspace, monkeypatch) -> SimpleNamespace:
    """A library as a worker process sees it. ``gateway.up`` says whether the
    gateway answers, ``gateway.replays`` whether it gets to the replays."""
    from app.memory import kb_proxy, source_ledger

    store = _open("philosophy", workspace.root)
    gateway = SimpleNamespace(up=True, replays=True)

    def answer(path: str, body: dict, timeout: int = 30) -> dict:
        if not gateway.up or (path.endswith("replay") and not gateway.replays):
            raise OSError("no answer")
        if path.endswith("replay"):
            replay = source_ledger.replay_kb(body["kb"], since_ts=body["since_ts"])
            return {"result": replay.to_dict()}
        assert path.endswith("get")
        query = {key: body[key] for key in ("ids", "where", "include") if body.get(key)}
        return {"result": store._collection.get(**query)}

    def settle() -> None:
        for thread in threading.enumerate():
            if thread.name.startswith("kb-replay-"):
                thread.join(timeout=10)

    monkeypatch.setattr(kb_proxy, "_internal_post", answer)
    client = kb_proxy._ProxyClient("philosophy")
    return SimpleNamespace(
        store=store, gateway=gateway, client=client, settle=settle,
        collection=client.get_collection(store._collection.name))


def _daily_pass() -> dict:
    from app.life_companion import _common
    from app.memory.source_ledger_daemon import _run_one_pass

    with pytest.MonkeyPatch.context() as silent:  # it reports what it fills
        silent.setattr(_common, "send_signal_alert", lambda *_, **__: None)
        return _run_one_pass()


def test_what_a_worker_deletes_while_the_gateway_is_down_is_deleted_later(worker):
    from app.memory import source_ledger as ledger
    from app.memory.library_store import write_passages

    write_passages("philosophy", worker.store._collection, ["p1", "p2"],
                   ["one", "two"], [{"n": 1}, {"n": 2}])
    worker.gateway.up = False
    worker.collection.delete(ids=["p1"])
    worker.settle()

    # A compacted ledger does not tell that there was a deletion.
    refused = ledger.compact_ledger("philosophy", force=True)
    assert refused.skipped_reason == "worker_writes_waiting"
    assert _texts(worker.store) == {"one", "two"}

    _daily_pass()

    assert _texts(worker.store) == {"two"}
    assert ledger.waiting_writes("philosophy") == []
    assert ledger.compact_ledger("philosophy", force=True).skipped_reason == ""


@pytest.mark.parametrize("first", ["replay", "fill"])
def test_a_change_to_a_document_the_ledger_does_not_have_is_not_lost(worker, first):
    """An update tells only what is new, so the rest comes from the library."""
    from app.memory import source_ledger as ledger

    stored = worker.store._collection
    stored.add(ids=["p1", "p2"], documents=["one", "two"],
               embeddings=[_fake_embed("one"), _fake_embed("two")],
               metadatas=[{"n": 1}, {"n": 2}])
    worker.gateway.up = False
    worker.collection.update(ids=["p1"], metadatas=[{"n": 11}])
    worker.collection.update(ids=["p2", "gone"], documents=["two again", "of nothing"])
    worker.settle()

    if first == "fill":
        ledger.bootstrap_kb("philosophy")
    _daily_pass()

    expected = {"p1": ("one", {"n": 11}), "p2": ("two again", {"n": 2})}
    found = stored.get()
    assert dict(zip(found["ids"], zip(found["documents"], found["metadatas"]))) == expected
    assert ledger.noted_rows("philosophy", stored.name) == expected
    assert ledger.waiting_writes("philosophy") == []


@pytest.mark.parametrize("reader", ["gateway", "worker"])
def test_a_waiting_change_counts_also_without_the_rest_in_the_ledger(worker, reader):
    from app.memory.library_store import add_entry, matching_ids, rows_now

    stored = worker.store._collection
    stored.add(ids=["p1", "p2"], documents=["one", "two"],
               embeddings=[_fake_embed("one"), _fake_embed("two")],
               metadatas=[{"status": "open"}, {"status": "open"}])
    worker.gateway.replays = False
    worker.collection.update(ids=["p1", "gone"], metadatas=[{"status": "resolved"}] * 2)
    worker.settle()
    collection = stored if reader == "gateway" else worker.collection

    assert rows_now("philosophy", collection, ["p1", "p2", "gone"]) == {
        "p1": ("one", {"status": "resolved"}), "p2": ("two", {"status": "open"})}
    assert matching_ids("philosophy", collection, {"status": "resolved"}) == ["p1"]

    add_entry("philosophy", collection, "p1", "one", {"status": "open"})
    worker.settle()
    _daily_pass()

    assert _labels(worker.store)["p1"] == {"status": "resolved"}


def test_a_replay_that_ends_while_the_library_is_read_is_not_missed(worker):
    from app.memory import source_ledger as ledger
    from app.memory.library_store import rows_now

    stored = worker.store._collection
    ledger.append_row("philosophy", stored.name, "p1", "one", {"n": 1})
    ledger.replay_kb("philosophy")
    worker.gateway.replays = False
    worker.collection.update(ids=["p1"], metadatas=[{"n": 2}])
    worker.settle()

    class Slow:
        name = stored.name

        def get(self, **what: Any) -> dict:
            found = stored.get(**what)
            _daily_pass()
            return found

    assert rows_now("philosophy", Slow(), ["p1"]) == {"p1": ("one", {"n": 2})}
    assert ledger.waiting_writes("philosophy") == []


def test_a_worker_without_the_gateway_keeps_the_labels_of_an_entry(worker):
    """The gateway not answering looks like an entry that is not there."""
    from app.memory.library_store import add_entry

    add_entry("philosophy", worker.collection, "p1", "one", {"status": "resolved"})
    worker.settle()
    _daily_pass()
    worker.gateway.up = False

    add_entry("philosophy", worker.collection, "p1", "one", {"status": "open"})
    worker.settle()
    _daily_pass()

    assert _labels(worker.store) == {"p1": {"status": "resolved"}}


def test_a_change_that_could_not_be_completed_keeps_waiting(worker, monkeypatch):
    from app.memory import source_ledger as ledger

    stored = worker.store._collection
    stored.add(ids=["p1"], documents=["one"], embeddings=[_fake_embed("one")],
               metadatas=[{"n": 1}])
    worker.gateway.up = False
    worker.collection.update(ids=["p1"], metadatas=[{"n": 11}])
    worker.settle()

    with monkeypatch.context() as broken:
        broken.setattr(type(stored), "get", _disk_full)
        assert ledger.replay_kb("philosophy", since_ts=0).rows_failed == 1
        _daily_pass()
    assert ledger.waiting_writes("philosophy")

    _daily_pass()

    assert _labels(worker.store) == {"p1": {"n": 11}}
    assert ledger.waiting_writes("philosophy") == []


def test_a_document_deleted_meanwhile_is_not_completed(worker, monkeypatch):
    from app.memory import source_ledger as ledger

    stored = worker.store._collection
    stored.add(ids=["p1"], documents=["one"], embeddings=[_fake_embed("one")],
               metadatas=[{"n": 1}])
    ledger.append_update("philosophy", stored.name, "p1", new_metadata={"n": 11})
    read_all = ledger.read_all

    def delete_after_reading(kb: str) -> Any:
        rows = list(read_all(kb))
        monkeypatch.setattr(ledger, "read_all", read_all)
        ledger.append_delete(kb, stored.name, "p1")
        return iter(rows)

    monkeypatch.setattr(ledger, "read_all", delete_after_reading)
    ledger.replay_kb("philosophy")

    assert ledger.noted_rows("philosophy", stored.name) == {"p1": None}


def test_a_worker_write_that_arrives_does_not_wait(worker):
    from app.memory import source_ledger as ledger

    worker.collection.add(ids=["p1"], documents=["one"], metadatas=[{"n": 1}])
    worker.settle()

    assert _texts(worker.store) == {"one"}
    assert ledger.waiting_writes("philosophy") == []


def test_a_replay_that_failed_is_tried_again(worker, workspace, monkeypatch):
    from app.memory import source_ledger as ledger

    with monkeypatch.context() as down:
        down.setattr(workspace.manager, "embed", _disk_full)
        worker.collection.add(ids=["p1"], documents=["one"], metadatas=[{"n": 1}])
        worker.settle()
    assert ledger.waiting_writes("philosophy")

    _daily_pass()

    assert _texts(worker.store) == {"one"}
    assert ledger.waiting_writes("philosophy") == []


def test_a_worker_write_that_cannot_be_marked_as_waiting_is_not_made(worker, monkeypatch):
    """Nothing would bring it in later, and compaction would drop a deletion."""
    from app.memory import source_ledger as ledger
    from app.memory.library_store import write_passages

    write_passages("philosophy", worker.store._collection, ["p1"], ["one"], [{"n": 1}])
    worker.gateway.up = False
    rows = len(list(ledger.read_all("philosophy")))
    replace = os.replace

    def disk_full(source: Any, target: Any) -> None:
        if str(target).endswith(".waiting.json"):
            raise OSError("disk full")
        replace(source, target)

    with monkeypatch.context() as full:
        full.setattr(ledger.os, "replace", disk_full)
        with pytest.raises(OSError):
            worker.collection.delete(ids=["p1"])

    assert len(list(ledger.read_all("philosophy"))) == rows


def test_a_worker_write_is_marked_as_waiting_on_the_disk_first(worker, monkeypatch):
    """After a power cut the mark could be gone and the deletion be there."""
    from app.memory import source_ledger as ledger

    folder = ledger.ledger_path("philosophy").parent
    fsync, append, steps = os.fsync, ledger._safe_append, []

    def note_fsync(handle: int) -> None:
        folder_itself = os.path.samestat(os.fstat(handle), folder.stat())
        steps.append("folder" if folder_itself else "file")
        fsync(handle)

    def note_append(path: Path, line: str) -> None:
        steps.append("ledger")
        append(path, line)

    monkeypatch.setattr(ledger.os, "fsync", note_fsync)
    monkeypatch.setattr(ledger, "_safe_append", note_append)
    worker.gateway.up = False
    worker.collection.add(ids=["p1"], documents=["one"], metadatas=[{"n": 1}])

    assert steps[:3] == ["file", "folder", "ledger"]


@pytest.mark.parametrize("write", [
    lambda col: col.add(ids=["p2"], documents=["two"], metadatas=[{"n": 2}]),
    lambda col: col.upsert(ids=["p1"], documents=["new"], metadatas=[{"n": 2}]),
    lambda col: col.update(ids=["p1"], metadatas=[{"n": 2}]),
    lambda col: col.delete(ids=["p1"]),
], ids=["add", "upsert", "update", "delete"])
def test_a_worker_is_told_when_its_write_is_lost(worker, monkeypatch, write):
    from app.memory import source_ledger
    from app.memory.library_store import write_passages

    write_passages("philosophy", worker.store._collection, ["p1"], ["one"], [{"n": 1}])
    monkeypatch.setattr(source_ledger, "_safe_append", _disk_full)

    with pytest.raises((OSError, RuntimeError)):
        write(worker.collection)


def test_all_a_worker_notes_of_a_text_is_marked_as_waiting(worker, monkeypatch):
    """A row noted before the mark would be forgotten if the worker stopped."""
    from app.memory import source_ledger
    from app.memory.library_store import delete_passages, update_labels, write_passages

    write_passages("philosophy", worker.store._collection, ["p1", "p2"],
                   ["one", "two"], [{"n": 1}, {"n": 2}])
    worker.gateway.replays = False
    marks: list[int] = []
    append = source_ledger._safe_append
    monkeypatch.setattr(source_ledger, "_safe_append", lambda *args, **kwargs: (
        marks.append(len(source_ledger.waiting_writes("philosophy"))), append(*args, **kwargs))[1])

    delete_passages("philosophy", worker.collection, lambda: ["p1"])
    update_labels("philosophy", worker.collection, ["p2"], {"n": 3})
    write_passages("philosophy", worker.collection, ["p3"], ["three"], [{"n": 4}])

    assert marks == [1, 2, 3]


def test_a_worker_empties_a_library_at_once(worker, monkeypatch):
    """Not a text that is replaced in between: its new half would stay."""
    from app.memory import library_store

    library_store.write_passages(
        "philosophy", worker.store._collection, ["p1"], ["one"], [{"n": 1}])
    ids_where, held = worker.collection.ids_where, []
    monkeypatch.setattr(worker.collection, "ids_where", lambda where: (
        held.append(library_store._CHANGES["philosophy"]._is_owned()), ids_where(where))[1])

    library_store.empty_collection("philosophy", None, worker.collection)
    worker.settle()

    assert held == [True]
    assert _texts(worker.store) == set()


def test_a_worker_also_empties_what_the_gateway_has_not_seen(worker):
    from app.memory.library_store import empty_collection

    worker.gateway.replays = False
    worker.collection.add(ids=["p1"], documents=["one"], metadatas=[{"n": 1}])

    empty_collection("philosophy", None, worker.collection)
    _daily_pass()

    assert _texts(worker.store) == set()


def test_when_the_waiting_writes_cannot_be_read_everything_is_replayed(worker):
    from app.memory import source_ledger as ledger
    from app.memory.library_store import write_passages

    write_passages("philosophy", worker.store._collection, ["p1", "p2"],
                   ["one", "two"], [{"n": 1}, {"n": 2}])
    worker.gateway.up = False
    worker.collection.delete(ids=["p1"])
    worker.settle()
    note = ledger.ledger_path("philosophy").with_name(".source_ledger.waiting.json")
    note.write_text("[17")

    refused = ledger.compact_ledger("philosophy", force=True)
    assert refused.skipped_reason == "worker_writes_waiting"
    _daily_pass()

    assert _texts(worker.store) == {"two"}
    assert ledger.waiting_writes("philosophy") == []


def test_a_worker_replaces_a_text_twice_before_the_gateway_has_the_first(worker):
    from app.memory.library_store import matching_ids, replace_passages

    where = {"source_file": "a.md"}
    worker.gateway.replays = False
    for version in ("first", "second"):
        replace_passages(
            "philosophy", worker.collection,
            lambda: matching_ids("philosophy", worker.collection, where),
            [f"id-{version}"], [version], [where])
    worker.settle()

    _daily_pass()

    assert _texts(worker.store) == {"second"}


@pytest.fixture
def unseen_guide(workspace, monkeypatch) -> SimpleNamespace:
    """A knowledge library in which a worker process has replaced guide.txt,
    and the gateway has not seen it yet."""
    from app.memory import kb_proxy, source_ledger

    store = _open("knowledge", workspace.root)
    store.add_document(
        _document(workspace.root / "first", "guide.txt", "apples"), uploaded=True)

    def answer(path: str, body: dict, timeout: int = 30) -> dict:
        if path.endswith("replay"):
            raise OSError("no answer")
        query = {key: body[key] for key in ("ids", "where", "include") if body.get(key)}
        return {"result": store._collection.get(**query)}

    monkeypatch.setattr(kb_proxy, "_internal_post", answer)
    stored = store._collection
    store._collection = kb_proxy._ProxyClient("knowledge").get_collection(stored.name)
    assert store.add_document(
        _document(workspace.root / "second", "guide.txt", "pears"),
        replaces="guide.txt", uploaded=True).success
    store._collection = stored
    assert all("apples" in text for text in _texts(store))
    assert source_ledger.waiting_writes("knowledge")
    return SimpleNamespace(store=store, daily_pass=_daily_pass)


@pytest.mark.parametrize("change", ["replace", "remove"])
def test_a_document_named_by_its_file_name_includes_what_a_worker_wrote(
        workspace, unseen_guide, change):
    store = unseen_guide.store
    if change == "replace":
        newest = _document(workspace.root / "third", "guide.txt", "plums")
        assert store.add_document(newest, replaces="guide.txt", uploaded=True).success
    else:
        assert store.remove_document("guide.txt") > 0
    unseen_guide.daily_pass()

    assert not any("apples" in text or "pears" in text for text in _texts(store))
    assert bool(_texts(store)) == (change == "replace")


def test_an_upload_sees_a_document_that_only_a_worker_has_written(workspace, worker):
    from app.api.kb_dedup import compute_content_hash, find_duplicate
    from app.memory.library_store import write_passages

    worker.gateway.replays = False
    write_passages("philosophy", worker.collection, ["p1"], ["one"], [
        {"source_file": "stoic.md", "content_hash": compute_content_hash(b"one")}])

    def found(name: str, content: bytes) -> str | None:
        duplicate = find_duplicate(new_content=content, new_filename=name,
                                   collection=worker.store._collection, kb="philosophy")
        return duplicate and duplicate.matched_by

    assert found("stoic.md", b"two") == "filename"
    assert found("other.md", b"one") == "content_hash"
    assert found("other.md", b"two") is None


def test_an_upload_is_not_compared_with_what_a_worker_has_replaced(workspace, worker):
    from app.api.kb_dedup import compute_content_hash, find_duplicate
    from app.memory.library_store import write_passages

    stored = worker.store._collection
    write_passages("philosophy", stored, ["p1", "p2"], ["old", "gone"], [
        {"source_file": "stoic.md", "content_hash": compute_content_hash(b"old")},
        {"source_file": "gone.md", "content_hash": compute_content_hash(b"gone")}])
    worker.gateway.replays = False
    worker.collection.delete(ids=["p1", "p2"])
    write_passages("philosophy", worker.collection, ["p3"], ["new"], [
        {"source_file": "stoic.md", "content_hash": compute_content_hash(b"new")}])
    assert _texts(worker.store) == {"old", "gone"}

    for name, content in (("other.md", b"old"), ("gone.md", b"another")):
        assert find_duplicate(new_content=content, new_filename=name,
                              collection=stored, kb="philosophy") is None


def test_a_label_change_keeps_that_of_a_worker_the_gateway_has_not_seen(worker):
    from app.memory.library_store import update_labels, write_passages

    stored = worker.store._collection
    write_passages("philosophy", stored, ["p1"], ["one"], [{"status": "shadow"}])
    worker.gateway.replays = False
    update_labels("philosophy", worker.collection, ["p1"], {"status": "active"})
    write_passages("philosophy", worker.collection, ["p2"], ["two"], [{"status": "new"}])
    worker.settle()

    changed = update_labels("philosophy", stored, ["p1", "p2", "p3"], {"read": "yes"})
    _daily_pass()

    expected = [{"status": "active", "read": "yes"}, {"status": "new", "read": "yes"}]
    assert changed == expected
    assert stored.get(ids=["p1", "p2"])["metadatas"] == expected


@pytest.mark.parametrize("up", [True, False])
def test_a_worker_does_not_take_the_name_of_an_entry_it_has_just_written(worker, up):
    from app.memory.library_store import add_entry

    worker.gateway.up, worker.gateway.replays = up, False
    add_entry("philosophy", worker.collection, "one", "the first", {"n": 1})
    with pytest.raises(ValueError, match="one"):
        add_entry("philosophy", worker.collection, "one", "the second", {"n": 2})
    worker.settle()
    worker.gateway.up = worker.gateway.replays = True
    _daily_pass()

    assert _texts(worker.store) == {"the first"}


@pytest.mark.parametrize("new", [[], ["new"]])
def test_the_gateway_replaces_what_a_worker_has_only_just_written(worker, new):
    from app.memory.library_store import matching_ids, replace_passages, write_passages

    where = {"source_file": "a.md"}
    worker.gateway.replays = False
    write_passages("philosophy", worker.collection, ["p1"], ["old"], [where])
    worker.settle()

    stored = worker.store._collection
    replace_passages("philosophy", stored, lambda: matching_ids("philosophy", stored, where),
                     [f"p-{text}" for text in new], new, [where] * len(new))
    _daily_pass()

    assert _texts(worker.store) == set(new)


def test_a_replay_does_not_wait_for_a_worker(worker):
    """Its replays would take every thread the gateway answers it with."""
    import fcntl
    from app.memory import source_ledger as ledger

    ledger.append_row("philosophy", worker.collection.name, "a", "a text", {"k": "v"})
    lock = ledger.ledger_path("philosophy").with_name(".library.lock")
    with lock.open("w") as held:   # as another process would
        fcntl.flock(held, fcntl.LOCK_EX)
        replay = threading.Thread(
            target=ledger.replay_kb, args=("philosophy",), kwargs={"since_ts": 0.0})
        replay.start()
        replay.join(timeout=5)
        waited = replay.is_alive()
    replay.join(timeout=5)

    assert not waited
    assert _texts(worker.store) == {"a text"}


def test_two_workers_replace_a_text_at_the_same_time(worker, monkeypatch):
    from app.memory import library_store
    from app.memory.library_store import matching_ids, replace_passages

    class PerWorker(dict):
        """A lock of one process is not known to another."""
        def setdefault(self, kb: str, lock: Any) -> Any:
            return super().setdefault((threading.get_ident(), kb), lock)

    monkeypatch.setattr(library_store, "_LOCKS", PerWorker())
    monkeypatch.setattr(library_store, "_CHANGES", PerWorker())
    where = {"source_file": "a.md"}
    both_looked = threading.Barrier(2)

    def find_old() -> list[str]:
        found = matching_ids("philosophy", worker.collection, where)
        with contextlib.suppress(threading.BrokenBarrierError):
            both_looked.wait(timeout=0.3)
        return found

    workers = [
        threading.Thread(target=replace_passages, args=(
            "philosophy", worker.collection, find_old, [f"id-{version}"], [version], [where]))
        for version in ("one", "other")]
    for each in workers:
        each.start()
    for each in workers:
        each.join(timeout=10)
    worker.settle()
    _daily_pass()

    assert len(_texts(worker.store)) == 1


def test_a_worker_empties_a_library(worker):
    from app.memory.library_store import empty_collection, write_passages

    write_passages("philosophy", worker.store._collection, ["p1", "p2"],
                   ["one", "two"], [{"n": 1}, {"n": 2}])

    empty_collection("philosophy", worker.client, worker.collection)
    worker.settle()

    assert _texts(worker.store) == set()


def test_a_library_without_its_database_is_filled_from_the_ledger(
        workspace, monkeypatch):
    """The way to change the embedding model in docs/MEMORY_ARCHITECTURE.md."""
    from app import paths
    from app.memory.library_store import write_passages

    databases = workspace.root / "databases"
    monkeypatch.setenv("CHROMA_DATA_ROOT", str(databases))
    monkeypatch.setattr(paths, "CHROMA_DATA_ROOT", databases)
    store = _open("philosophy", databases)
    write_passages("philosophy", store._collection, ["p1"], ["one"], [{"n": 1}])

    (databases / "philosophy").rename(databases / "philosophy.corrupt_2026")
    for cache in ("_kb_clients", "_clients_by_path", "_collections", "_count_cache"):
        monkeypatch.setattr(workspace.manager, cache, {})

    drift = _daily_pass()["drifts"]

    assert list(drift) == ["philosophy"]
    assert _texts(_open("philosophy", databases)) == {"one"}


def test_two_label_changes_at_once_are_both_kept(workspace, monkeypatch):
    from app.memory.library_store import update_labels, write_passages

    store = _open("tensions", workspace.root)
    col = store._collection
    write_passages("tensions", col, ["p1"], ["text"], [{"a": 0, "b": 0}])
    other = threading.Thread(
        target=update_labels, args=("tensions", col, ["p1"], {"b": 1}))
    get = col.get

    class Slow:
        """The collection, with the other change starting after the first read."""

        def __getattr__(self, name: str) -> Any:
            return getattr(col, name)

        def get(self, **query: Any) -> Any:
            found = get(**query)
            other.start()
            other.join(timeout=0.3)
            return found

    update_labels("tensions", Slow(), ["p1"], {"a": 1})
    other.join(timeout=10)

    assert _labels(store)["p1"] == {"a": 1, "b": 1}


def test_filling_the_ledger_waits_for_a_deletion(workspace):
    """A passage read before it is deleted would be noted as a new one."""
    from app.memory.library_store import library_lock
    from app.memory.source_ledger import bootstrap_kb

    store = _open("philosophy", workspace.root)
    store._collection.add(ids=["p1"], documents=["not in the ledger"],
                          embeddings=[_fake_embed("x")], metadatas=[{"k": "v"}])
    filling = threading.Thread(target=bootstrap_kb, args=("philosophy",))
    with library_lock("philosophy"):
        filling.start()
        filling.join(timeout=0.3)
        assert filling.is_alive()
        store._collection.delete(ids=["p1"])
    filling.join(timeout=10)
    assert _replayed("philosophy", store._collection.name) == set()


# ── The fiction library itself ───────────────────────────────────────


def test_fiction_with_other_vectors_is_kept(workspace, caplog):
    from app import fiction_inspiration as fiction

    col = workspace.manager.get_client().get_or_create_collection(
        fiction.LITERATURE_COLLECTION_NAME)
    col.add(ids=["a"], documents=["a chapter"], embeddings=[[0.1] * 384])

    with caplog.at_level(logging.ERROR):
        kept = fiction._get_collection()

    assert kept.get()["documents"] == ["a chapter"]
    assert "dimension mismatch" in caplog.text


def _book(topic: str) -> str:
    """Long enough for more than one round of storing."""
    return "\n\n".join(
        f"# Chapter {n}\n\n" + f"The {topic} story goes on in part {n}. " * 60
        for n in range(130))


def test_a_book_is_replaced_as_a_whole_or_not_at_all(workspace, upload, monkeypatch):
    from app import fiction_inspiration as fiction
    from app.api.fiction import save_book

    assert save_book(_book("apples"), "book.md") > 100
    col = fiction._get_collection()
    before = set(col.get()["documents"])

    # The embedding model goes down near the end of the book.
    left = iter(range(110))

    def embed(text: str) -> list[float]:
        if next(left, None) is None:
            raise RuntimeError("embedding model is down")
        return _fake_embed(text)

    monkeypatch.setattr(workspace.manager, "embed", embed)
    with pytest.raises(RuntimeError):
        save_book(_book("pears"), "book.md")

    assert set(col.get()["documents"]) == before


def test_reading_the_books_again_skips_one_deleted_meanwhile(
        workspace, fiction_folder, monkeypatch):
    from app import fiction_inspiration as fiction
    from app.api.fiction import remove_book, save_book

    folder = fiction_folder / "texts"
    for name in ("a.md", "b.md"):
        save_book(f"The text of {name}. " * 40, name)
    ingest = fiction.ingest_book

    def ingest_and_delete_the_next(path: Path, **options: Any) -> dict:
        remove_book("b.md")
        return ingest(path, **options)

    monkeypatch.setattr(fiction, "ingest_book", ingest_and_delete_the_next)
    result = fiction.ingest_library(folder)

    assert result["books_ingested"] == 1
    assert {labels["source_file"] for labels in
            fiction._get_collection().get()["metadatas"]} == {"a.md"}


def test_reading_the_books_again_waits_for_an_upload(workspace, upload):
    from app import fiction_inspiration as fiction
    from app.memory.library_store import text_turn

    folder = workspace.root / "fiction_texts"
    folder.mkdir(exist_ok=True)
    (folder / "a.md").write_text("The old text. " * 60)
    reading = threading.Thread(target=fiction.ingest_library, args=(folder,))
    with text_turn("fiction"):
        reading.start()
        reading.join(timeout=0.3)
        assert reading.is_alive()
        (folder / "a.md").write_text("The new text. " * 60)
    reading.join(timeout=10)
    assert all("new" in text for text in fiction._get_collection().get()["documents"])


@pytest.mark.parametrize("fails", [False, True])
def test_saving_a_text_leaves_the_files_beside_it_alone(tmp_path, fails):
    from app.memory.library_store import saved_file

    (tmp_path / "guide.md").write_text("before")
    beside = {".guide.md.old": "my backup", ".guide.md.new": "my draft"}
    for name, text in beside.items():
        (tmp_path / name).write_text(text)

    try:
        with saved_file(tmp_path / "guide.md", "after"):
            assert (tmp_path / "guide.md").read_text() == "after"
            if fails:
                raise RuntimeError("not stored")
    except RuntimeError:
        assert fails

    assert {file.name: file.read_text() for file in tmp_path.iterdir()} == {
        "guide.md": "before" if fails else "after", **beside}


def test_a_text_that_a_worker_gave_another_name_does_not_go_with_the_old_one(worker):
    from app.memory.library_store import matching_ids, update_labels, write_passages

    write_passages("philosophy", worker.store._collection, ["p1", "p2"], ["one", "two"],
                   [{"source_file": "a.md"}] * 2)
    worker.gateway.replays = False
    update_labels("philosophy", worker.collection, ["p1"], {"source_file": "b.md"})
    worker.settle()

    assert matching_ids("philosophy", worker.store._collection, {"source_file": "a.md"}) == ["p2"]
    assert worker.store.remove_by_source("a.md") == 1
    worker.gateway.replays = True
    _daily_pass()

    assert _texts(worker.store) == {"one"}
    assert _replayed("philosophy", worker.store._collection.name) == {"p1"}


def test_two_backups_of_one_second_do_not_write_into_one_file(tmp_path):
    from app.healing.db_backup import _PART, _unfinished

    target = tmp_path / "chromadb-20261228T120000Z.tar.gz"
    one, other = _unfinished(target), _unfinished(target)

    assert one != other
    assert one.parent == target.parent and {one.suffix, other.suffix} == {_PART}


@pytest.mark.parametrize("library", ["knowledge", "episteme", "philosophy"])
def test_a_deletion_that_waited_for_a_new_version_deletes_that_one(workspace, library):
    """Both versions share a passage. With the ids of the old one, the rest of
    the new one would stay, without it."""
    from app.memory.library_store import library_lock, passage_ids, replace_passages

    store = _open(library, workspace.root)
    key = "source_path" if library == "knowledge" else "source_file"

    def save(*texts: str) -> None:
        ids = passage_ids("p", "a.md", list(texts))
        replace_passages(library, store._collection, lambda: [
            name for name in store._collection.get()["ids"] if name not in ids],
            ids, list(texts), [{key: "a.md", "source": "a.md"}] * len(texts))

    save("shared", "old")
    remove = store.remove_document if library == "knowledge" else store.remove_by_source
    deletion = threading.Thread(target=remove, args=("a.md",))
    with library_lock(library):
        deletion.start()
        deletion.join(timeout=0.3)
        save("shared", "new")
    deletion.join(timeout=10)

    assert _texts(store) == set()
    assert _replayed(library, store._collection.name) == set()


@pytest.mark.parametrize("library", ["episteme", "experiential", "aesthetics", "tensions"])
def test_replaced_lessons_take_no_places_in_a_search(workspace, library, monkeypatch):
    from app.memory import library_store
    from app.retrieval.orchestrator import RetrievalOrchestrator
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    texts = [f"refunds v{n}" for n in range(7)] + ["how refunds are paid back"]
    store = _open(library, workspace.root)
    library_store.write_passages(library, store._collection, [f"p{n}" for n in range(8)], texts, [
        *({"status": "active", "skill_record_id": f"r{n}"} for n in range(7)), {"title": "x"}])
    for n in range(7):
        assert integrator.update_record(SkillRecord(
            id=f"r{n}", topic="refunds", content_markdown="", kb=library, status="superseded"))

    assert [hit["text"] for hit in store.search_all("refunds", 1)] != texts[-1:]
    assert [hit["text"] for hit in store.query("refunds", 1)] == texts[-1:]
    monkeypatch.setattr(library_store, "store_for_collection", lambda _name: store)
    hits = RetrievalOrchestrator._retrieve_one(
        "refunds", store._collection.name, 1, None, 0.1, current_lessons_only=True)
    assert [hit["text"] for hit in hits] == texts[-1:]


@pytest.mark.parametrize("broken", ["embed", "lesson_statuses"])
def test_a_withdrawn_lesson_stays_away_when_the_search_fails(workspace, monkeypatch, broken):
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    for name in ("r1", "r2"):
        assert integrator.update_record(SkillRecord(
            id=name, topic="refunds", content_markdown="", kb="episteme", status="active"))
    # A worker process withdrew one. The index does not have it yet.
    real = integrator.lesson_statuses
    monkeypatch.setattr(integrator, "lesson_statuses", lambda ids: {
        name: "archived" if name == "r1" else status for name, status in real(ids).items()})

    def fail(*_args: Any) -> None:
        raise RuntimeError("does not answer")

    monkeypatch.setattr(*(
        (workspace.manager, "embed", fail) if broken == "embed"
        else (integrator, "lesson_statuses", fail)))

    found = [lesson.id for lesson, _ in integrator.search_skills_scored("refunds")]
    assert found == (["r2"] if broken == "embed" else [])


@pytest.mark.parametrize("where, matching", [
    ({"status": "active"}, {"p1"}),
    ({"status": {"$eq": "active"}}, {"p1"}),
    ({"status": {"$ne": "active"}}, {"p2", "p3"}),
    ({"status": {"$in": ["active", "shadow"]}}, {"p1", "p2"}),
    ({"status": {"$nin": ["shadow"]}}, {"p1", "p3"}),
    ({"part": {"$gt": 1}}, {"p2", "p3"}),
    ({"part": {"$gte": 2}}, {"p2", "p3"}),
    ({"part": {"$lt": 2}}, {"p1"}),
    ({"part": {"$lte": 2}}, {"p1", "p2"}),
    ({"$and": [{"part": {"$gt": 1}}, {"status": "shadow"}]}, {"p2"}),
    ({"$or": [{"part": 3}, {"status": "active"}]}, {"p1", "p3"}),
    ({"$and": [{"part": {"$gt": 0}}, {"$or": [{"part": 1}, {"part": 3}]}]}, {"p1", "p3"}),
])
def test_a_filter_means_the_same_for_what_the_library_does_not_have_yet(
        worker, where, matching):
    from app.memory.library_store import matching_ids

    worker.gateway.replays = False
    worker.collection.add(
        ids=["p1", "p2", "p3"], documents=["one", "two", "three"],
        metadatas=[{"part": 1, "status": "active"}, {"part": 2, "status": "shadow"}, {"part": 3}])
    worker.settle()
    assert _texts(worker.store) == set()
    for collection in (worker.store._collection, worker.collection):
        assert set(matching_ids("philosophy", collection, where)) == matching

    worker.gateway.replays = True
    _daily_pass()
    assert set(worker.store._collection.get(where=where)["ids"]) == matching
    worker.collection.delete(where=where)
    worker.settle()
    assert set(worker.store._collection.get()["ids"]) == {"p1", "p2", "p3"} - matching


def test_a_filter_that_is_not_known_deletes_nothing(worker):
    worker.gateway.replays = False
    worker.collection.add(ids=["p1"], documents=["one"], metadatas=[{"part": 1}])
    worker.settle()

    with pytest.raises(ValueError):
        worker.collection.delete(where={"part": {"$like": "1"}})

    assert _replayed("philosophy", worker.store._collection.name) == {"p1"}


@pytest.mark.parametrize("fails", ["the last batch", "removing the old ones"])
@pytest.mark.parametrize("as_worker", [False, True])
@pytest.mark.parametrize("earlier", [{}, {"x1": "one", "x2": "two", "x9": "nine"}])
def test_a_text_that_was_stored_in_part_is_taken_back(
        workspace, monkeypatch, worker, fails, as_worker, earlier):
    from app.memory import library_store
    from app.memory.library_store import replace_passages, write_passages

    store = worker.store
    if earlier:
        write_passages("philosophy", store._collection, list(earlier),
                       list(earlier.values()), [{"part": name} for name in earlier])
    collection = worker.collection if as_worker else store._collection
    noted = _noted("philosophy", store._collection.name)
    monkeypatch.setattr(library_store, "_BATCH", 1)
    method = "upsert" if fails == "the last batch" else "delete"
    real, calls = getattr(type(collection), method), []

    def fail_once(self: Any, **rows: Any) -> None:
        calls.append(rows)
        if len(calls) == (3 if method == "upsert" else 1):
            _disk_full()
        assert method == "delete" or len(rows["ids"]) == 1, "more than fit in a batch"
        real(self, **rows)

    monkeypatch.setattr(type(collection), method, fail_once)
    with pytest.raises(OSError):
        replace_passages(
            "philosophy", collection, lambda: ["x9", "x9"], ["x1", "x2", "x3"],
            ["new one", "new two", "new three"], [{"part": "new", "status": "shadow"}] * 3)
    worker.settle()

    now = store._collection.get(include=["documents", "metadatas"])
    assert dict(zip(now["ids"], now["documents"])) == earlier
    assert now["metadatas"] == [{"part": name} for name in now["ids"]]
    assert _noted("philosophy", store._collection.name) == noted


def _noted(library: str, collection: str) -> dict[str, tuple[str, dict]]:
    """What a rebuild from the source ledger would bring back."""
    from app.memory.source_ledger import noted_rows

    return {name: row for name, row in noted_rows(library, collection).items() if row}


def _save_lesson(name: str, status: str) -> None:
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillRecord

    assert integrator.update_record(SkillRecord(
        id=name, topic="refunds", content_markdown="", kb="episteme", status=status))


def test_counting_the_uses_of_a_lesson_does_not_bring_it_back(workspace, monkeypatch):
    """A worker process replaced it. The index still says that it is active."""
    from app.memory import kb_proxy
    from app.self_improvement import evaluator, integrator
    from app.transfer_memory import promotion

    for name, status in (("r1", "active"), ("r2", "active"), ("r3", "shadow")):
        _save_lesson(name, status)
    looked_at = integrator.load_record("r3")
    with monkeypatch.context() as worker:
        def no_answer(*_a: Any, **_k: Any) -> dict:
            raise OSError("no answer")

        worker.setattr(kb_proxy, "_internal_post", no_answer)
        worker.setattr(workspace.manager, "get_client",
                       lambda: kb_proxy._ProxyClient("memory"))
        _save_lesson("r1", "superseded")
        _save_lesson("r3", "archived")
        for thread in threading.enumerate():
            if thread.name.startswith("kb-replay-"):
                thread.join(timeout=10)

    assert [lesson.id for lesson in integrator.list_records()] == ["r2"]
    monkeypatch.setattr(evaluator, "_pending_hits", {"r1": 2, "r2": 3, "gone": 1})
    assert evaluator.flush_hits() == 2
    assert not promotion._promote(looked_at)

    for name, status, uses in (("r1", "superseded", 2), ("r2", "active", 3), ("r3", "archived", 0)):
        lesson = integrator.load_record(name)
        assert (lesson.status, lesson.usage_count) == (status, uses)
    assert integrator.lesson_statuses(["r1", "r2", "r3"]) == {
        "r1": "superseded", "r2": "active", "r3": "archived"}


@pytest.mark.parametrize("status", ["superseded", "archived"])
def test_a_withdrawn_lesson_is_not_current_when_its_passage_says_so_too(workspace, status):
    from app.self_improvement.lessons import best_current

    _save_lesson("r1", status)
    _save_lesson("r2", "active")
    hits = [{"text": name, "metadata": {"status": said, "skill_record_id": name}}
            for name, said in (("r1", status), ("r2", "active"))]

    assert [hit["text"] for hit in best_current(lambda n: hits[:n], 5)] == ["r2"]


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_a_text_that_only_its_owner_can_read_stays_that(tmp_path, mode):
    from app.memory.library_store import saved_file

    file = tmp_path / "guide.md"
    file.write_text("before")
    file.chmod(mode)

    with saved_file(file, "after"):
        assert (file.read_text(), file.stat().st_mode & 0o777) == ("after", mode)
    with pytest.raises(RuntimeError), saved_file(file, "later"):
        raise RuntimeError("the library is down")

    assert (file.read_text(), file.stat().st_mode & 0o777) == ("after", mode)


@pytest.mark.parametrize("way", ["replace", "put", "worker", "rebuild"])
def test_a_new_version_does_not_keep_the_labels_of_the_old_one(worker, way):
    """ChromaDB only adds the labels of a new version to those it has."""
    from app.memory import source_ledger
    from app.memory.library_store import put_entry, replace_passages

    col = worker.store._collection
    put_entry("philosophy", col, "x1", "one", {"part": 1, "status": "shadow"})
    if way == "put":
        put_entry("philosophy", col, "x1", "one", {"part": 2})
    elif way == "rebuild":
        source_ledger.append_row("philosophy", col.name, "x1", "one", {"part": 2})
        assert source_ledger.replay_kb("philosophy").ok
    else:
        replace_passages("philosophy", worker.collection if way == "worker" else col,
                         lambda: [], ["x1"], ["one"], [{"part": 2}])
        worker.settle()

    assert col.get()["metadatas"] == [{"part": 2}]


@pytest.fixture
def lessons(workspace, monkeypatch) -> SimpleNamespace:
    """Store lessons in the research library as the self-improver does."""
    from app.episteme import vectorstore
    from app.self_improvement import integrator
    from app.self_improvement.types import SkillDraft

    store, closed = _open("episteme", workspace.root), []
    monkeypatch.setattr(vectorstore, "_store", store)
    monkeypatch.setattr(integrator, "novelty_report", lambda *_a, **_k: SimpleNamespace(
        decision=None, nearest_distance=1.0, nearest_kb=""))
    monkeypatch.setattr(integrator, "update_gap_status", lambda gap, *_a, **_k: closed.append(gap))

    def learn(text: str, **more: Any) -> Any:
        return integrator.integrate(SkillDraft(
            id="", topic="refunds", content_markdown=text, rationale="",
            proposed_kb="episteme", **more))

    def found() -> list[list[str]]:
        """What a search in the library, one in the index and the list show."""
        return [[hit["text"] for hit in store.query("refunds", 5)],
                [lesson.content_markdown for lesson in integrator.search_skills("refunds", 5)],
                [lesson.content_markdown for lesson in integrator.list_records()]]

    return SimpleNamespace(learn=learn, found=found, store=store, closed=closed)


@pytest.mark.parametrize("fails", [None, "episteme", "skill_records"])
def test_a_lesson_replaces_another_only_when_it_is_stored(workspace, lessons, monkeypatch, fails):
    """Neither library nor index may keep a part of one that failed: a rebuild
    would show it, and the novelty check would take it for known."""
    old = lessons.learn("refunds take ten days")
    kept = [lessons.store._collection, workspace.manager.get_client().get_or_create_collection(
        "skill_records")]
    real = type(kept[0]).upsert
    seen = []

    def upsert(self: Any, **rows: Any) -> None:
        seen.append(lessons.found())
        if fails and fails in self.name:
            _disk_full()
        real(self, **rows)

    with monkeypatch.context() as broken:
        broken.setattr(type(kept[0]), "upsert", upsert)
        new = lessons.learn("refunds take five days", supersedes=[old.id], created_from_gap="g1")

    assert (new is None, lessons.closed) == ((True, []) if fails else (False, ["g1"]))
    text = "refunds take ten days" if fails else "refunds take five days"
    assert lessons.found() == [[text]] * 3
    assert seen[:2] == [[["refunds take ten days"]] * 3] * len(seen[:2]), "found too early"
    if fails:
        assert [col.get()["ids"] for col in kept] == [[old.id], [old.id]]
        for library, col in zip(("episteme", "memory"), kept):
            assert [name for name, row in _noted(library, col.name).items() if row] == [old.id]


def test_a_lesson_that_fails_leaves_another_of_the_same_second_alone(lessons, monkeypatch):
    from app.self_improvement import integrator

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(integrator, "datetime", _Clock)
    lessons.learn("refunds take ten days")
    with monkeypatch.context() as broken:
        broken.setattr(integrator, "_persist_record", lambda *_: False)
        assert lessons.learn("refunds take five days") is None

    assert lessons.found() == [["refunds take ten days"]] * 3


@pytest.mark.parametrize("there", [True, False])
def test_an_entry_that_could_not_be_stored_is_taken_back(workspace, monkeypatch, there):
    """Its new version was in the ledger, so a rebuild made it what it never was."""
    from app.memory.library_store import put_entry

    col = _open("philosophy", workspace.root)._collection
    if there:
        put_entry("philosophy", col, "x1", "before", {"status": "archived"})
    with monkeypatch.context() as broken:
        real, calls = type(col).upsert, []

        def upsert(self: Any, **rows: Any) -> None:
            calls.append(rows)
            if len(calls) == 1:
                _disk_full()
            real(self, **rows)

        broken.setattr(type(col), "upsert", upsert)
        with pytest.raises(OSError):
            put_entry("philosophy", col, "x1", "after", {"status": "active"})

    before = ("before", {"status": "archived"}) if there else None
    assert _noted("philosophy", col.name).get("x1") == before
    assert col.get()["documents"] == (["before"] if there else [])
