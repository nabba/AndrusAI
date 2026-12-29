"""Tests for the :Belief Neo4j projection (app.subia.belief.neo4j_mirror)
and the BeliefStore wiring that calls into it.

Strategy: monkeypatch `_get_driver` to return a MagicMock driver so we can
assert Cypher + params without a running Neo4j. For BeliefStore tests, we
also mock `app.control_plane.db.execute` and the chromadb embed function
so the SQL path is exercised in-memory.
"""

from __future__ import annotations

import itertools
import re
import sys
import time
from unittest.mock import MagicMock, patch
from collections.abc import Callable
from contextlib import contextmanager

import pytest

# Mock only what's safe to mock without breaking other tests' imports:
#   - psycopg2 internals (driver is installed but we don't want real DB I/O)
# Do NOT mock chromadb (installed and used by other tests via dotted imports).
# Do NOT mock app.control_plane / app.control_plane.db (test_control_plane.py
# needs the real package; the real `execute()` returns None gracefully when
# no Postgres pool is configured, which is what our test path expects).
_MOCK_MODULES = ["psycopg2", "psycopg2.pool", "psycopg2.extras"]
for _mod_name in _MOCK_MODULES:
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = MagicMock()


@contextmanager
def _mock_driver():
    """Patch neo4j_mirror._get_driver to return a session-recording mock.

    Yields the (driver_mock, session_mock) so tests can assert on
    .run() calls. Also resets the module's sticky state on entry/exit.
    """
    from app.subia.belief import neo4j_mirror
    neo4j_mirror._reset_for_tests()
    session_mock = MagicMock()
    session_mock.__enter__ = MagicMock(return_value=session_mock)
    session_mock.__exit__ = MagicMock(return_value=False)
    driver_mock = MagicMock()
    driver_mock.session.return_value = session_mock
    with patch.object(neo4j_mirror, "_get_driver", return_value=driver_mock):
        yield driver_mock, session_mock
    neo4j_mirror._reset_for_tests()


# ═════════════════════════════════════════════════════════════════════════
# mirror_belief
# ═════════════════════════════════════════════════════════════════════════

class TestMirrorBelief:
    def test_mirror_belief_full_fields(self):
        from app.subia.belief import neo4j_mirror
        from datetime import datetime, timezone

        with _mock_driver() as (_, session):
            ts = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
            ok = neo4j_mirror.mirror_belief(
                "b-1",
                domain="user_model",
                confidence=0.7,
                belief_status="ACTIVE",
                formed_at=ts,
            )
        assert ok is True
        session.run.assert_called_once()
        cypher, params = session.run.call_args[0]
        assert "MERGE (b:Belief {belief_id: $belief_id})" in cypher
        assert "ON CREATE SET b.formed_at = $formed_at" in cypher
        assert "b.domain = $domain" in cypher
        assert "b.confidence = $confidence" in cypher
        assert "b.belief_status = $belief_status" in cypher
        assert params["belief_id"] == "b-1"
        assert params["domain"] == "user_model"
        assert params["confidence"] == 0.7
        assert params["belief_status"] == "ACTIVE"
        assert params["formed_at"] == ts.isoformat()

    def test_mirror_belief_partial_status_only(self):
        """Update path: only belief_status passed — domain/confidence not clobbered."""
        from app.subia.belief import neo4j_mirror

        with _mock_driver() as (_, session):
            ok = neo4j_mirror.mirror_belief("b-2", belief_status="RETRACTED")
        assert ok is True
        cypher, params = session.run.call_args[0]
        assert "b.belief_status = $belief_status" in cypher
        assert "b.domain = $domain" not in cypher
        assert "b.confidence = $confidence" not in cypher
        assert "ON CREATE SET b.formed_at" not in cypher
        assert params == {"belief_id": "b-2", "belief_status": "RETRACTED"}

    def test_mirror_belief_partial_confidence_only(self):
        from app.subia.belief import neo4j_mirror

        with _mock_driver() as (_, session):
            ok = neo4j_mirror.mirror_belief("b-3", confidence=0.42)
        assert ok is True
        cypher, params = session.run.call_args[0]
        assert "b.confidence = $confidence" in cypher
        assert "b.domain = $domain" not in cypher
        assert params["confidence"] == 0.42

    def test_mirror_belief_empty_id_returns_false(self):
        from app.subia.belief import neo4j_mirror
        assert neo4j_mirror.mirror_belief("") is False

    def test_mirror_belief_unavailable_neo4j_returns_false(self):
        """When _get_driver returns None, mirror is a graceful no-op."""
        from app.subia.belief import neo4j_mirror
        neo4j_mirror._reset_for_tests()
        with patch.object(neo4j_mirror, "_get_driver", return_value=None):
            ok = neo4j_mirror.mirror_belief("b-x", domain="user_model")
        assert ok is False
        neo4j_mirror._reset_for_tests()

    def test_mirror_belief_neo4j_raises_caught(self):
        """A Cypher exception is caught and returns False."""
        from app.subia.belief import neo4j_mirror

        with _mock_driver() as (_, session):
            session.run.side_effect = RuntimeError("connection lost")
            ok = neo4j_mirror.mirror_belief("b-4", confidence=0.5)
        assert ok is False


# ═════════════════════════════════════════════════════════════════════════
# A status that comes late
# ═════════════════════════════════════════════════════════════════════════

class _Graph:
    """The beliefs in Neo4j, for the few queries that are sent to it. A second
    node of ``b-1`` is ``b-1 again``."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.written_at: dict[str, str] = {}
        self.clock: Callable[[], str] = lambda: str(time.perf_counter_ns())

    def __enter__(self) -> "_Graph":
        return self

    def __exit__(self, *_: object) -> bool:
        return False

    def session(self) -> "_Graph":
        return self

    def run(self, cypher: str, params: dict | None = None) -> list[dict]:
        if cypher.startswith("MATCH"):
            return [{"id": name.split()[0], "status": node.get("belief_status"),
                     "written_at": self.written_at.get(name)}
                    for name, node in self.nodes.items()]
        if "old_id" in params:
            for key in params.values():
                self.nodes.setdefault(key, {})
            return []
        self.nodes.setdefault(params["belief_id"], {})
        now = self.clock()
        for name in self.nodes:
            if name.split()[0] == params["belief_id"]:
                self._write(name, cypher, params, now)
        return []

    def _write(self, name: str, cypher: str, params: dict, now: str) -> None:
        node = self.nodes[name]
        if "seen" in params:
            locked, _, rest = cypher.partition(
                "WITH b WHERE (coalesce(toString(b.last_synced_at), '') + ' ' + "
                "coalesce(b.belief_status, '')) IN $seen")
            assert "SET b.belief_id = $belief_id" in locked and "b.last_synced_at =" in rest
            state = f"{self.written_at.get(name, '')} {node.get('belief_status', '')}"
            if state not in params["seen"]:
                return
            cypher = rest
        self.written_at[name] = now
        always, _, unless = cypher.partition("WITH b WHERE")
        if unless:
            assert "NOT coalesce(b.belief_status, '') IN $stays" in unless
            assert "b.last_synced_at = datetime()" in always       # locks the node first
            if node.get("belief_status", "") in params["stays"]:
                cypher = always
        for field in re.findall(r"(?:SET |, )b\.(\w+) = \$\1\b", cypher):
            node[field] = params[field]


@pytest.fixture
def graph() -> _Graph:
    from app.subia.belief import neo4j_mirror

    neo4j_mirror._reset_for_tests()
    beliefs = _Graph()
    with patch.object(neo4j_mirror, "_get_driver", return_value=beliefs), \
         patch.object(neo4j_mirror, "is_available", return_value=True):
        yield beliefs
    neo4j_mirror._reset_for_tests()


class TestAStatusThatComesLate:
    @pytest.mark.parametrize("statuses,last", [
        (("ACTIVE", "SUPERSEDED"), "SUPERSEDED"),
        (("ACTIVE", "RETRACTED"), "RETRACTED"),
        (("SUSPENDED", "SUPERSEDED"), "SUPERSEDED"),
        (("ACTIVE", "SUPERSEDED", "RETRACTED"), "RETRACTED"),
        (("ACTIVE", "SUSPENDED", "RETRACTED"), "RETRACTED"),
    ])
    def test_a_replaced_belief_never_becomes_active_again(self, graph, statuses, last):
        from app.subia.belief import neo4j_mirror

        for order in itertools.permutations(statuses):
            graph.nodes.clear()
            for status in order:
                assert neo4j_mirror.mirror_belief("b-1", domain="d", belief_status=status)
            assert graph.nodes["b-1"]["belief_status"] == last, order

    def test_a_suspended_belief_can_become_active_again(self, graph):
        from app.subia.belief import neo4j_mirror

        for status in ("ACTIVE", "SUSPENDED", "ACTIVE"):
            neo4j_mirror.mirror_belief("b-1", belief_status=status)
            assert graph.nodes["b-1"]["belief_status"] == status

    def test_what_is_written_late_is_only_kept_from_the_status(self, graph):
        from app.subia.belief import neo4j_mirror

        neo4j_mirror.mirror_belief("b-1", belief_status="SUPERSEDED")
        neo4j_mirror.mirror_belief("b-1", domain="d", confidence=0.9, belief_status="ACTIVE")
        assert graph.nodes["b-1"] == {
            "belief_status": "SUPERSEDED", "domain": "d", "confidence": 0.9}

    def _reconcile(self, in_postgres: dict[str, str]) -> dict[str, int]:
        from app.memory import belief_outbox

        rows = [{"belief_id": key, "domain": "d", "confidence": 0.9, "belief_status": status,
                 "formed_at": None} for key, status in in_postgres.items()]
        with patch.object(belief_outbox, "_fetch_all_postgres_beliefs", return_value=rows):
            return belief_outbox.reconcile_belief_outbox()

    def test_the_reconciler_corrects_a_status(self, graph):
        """The write of a status failed, or the node only stands for an edge."""
        from app.subia.belief import neo4j_mirror

        for key in ("replaced", "same", "suspended"):
            neo4j_mirror.mirror_belief(key, domain="d", belief_status="ACTIVE")
        neo4j_mirror.mirror_supersession("replaced", "stub")
        in_postgres = {"replaced": "SUPERSEDED", "same": "ACTIVE", "suspended": "SUSPENDED",
                       "stub": "ACTIVE", "missing": "RETRACTED"}

        assert self._reconcile(in_postgres)["synced"] == 4
        assert {key: node["belief_status"] for key, node in graph.nodes.items()} == in_postgres
        assert self._reconcile(in_postgres)["synced"] == 0

    @pytest.mark.parametrize("wrong", ["RETRACTED", "SUPERSEDED"])
    def test_the_reconciler_goes_by_postgres(self, graph, wrong):
        """Neo4j says that it was withdrawn, and in Postgres that never happened."""
        from app.subia.belief import neo4j_mirror

        neo4j_mirror.mirror_belief("b-1", belief_status=wrong)
        assert self._reconcile({"b-1": "ACTIVE"})["synced"] == 1
        assert graph.nodes["b-1"]["belief_status"] == "ACTIVE"
        assert self._reconcile({"b-1": "ACTIVE"})["synced"] == 0

    @pytest.mark.parametrize("again", ["ACTIVE", "SUPERSEDED", None])
    @pytest.mark.parametrize("status", ["ACTIVE", "SUPERSEDED", "RETRACTED"])
    @pytest.mark.parametrize("first", ["b-1", "b-1 again"])
    def test_the_reconciler_corrects_each_node_of_a_belief(self, graph, status, again, first):
        """Two writers made one each, and both were last written in the same moment."""
        twins = {"b-1": {"belief_status": status}, "b-1 again": {"belief_status": again} if again else {}}
        graph.nodes = dict(sorted(twins.items(), key=lambda twin: twin[0] != first))
        graph.written_at = dict.fromkeys(twins, "now")
        self._reconcile({"b-1": status})
        assert {node["belief_status"] for node in graph.nodes.values()} == {status}
        assert self._reconcile({"b-1": status})["synced"] == 0

    def test_the_reconciler_leaves_a_change_in_the_moment_of_the_last_one(self, graph):
        from app.memory import belief_outbox
        from app.subia.belief import neo4j_mirror

        def read_before_a_change() -> list[dict]:
            neo4j_mirror.mirror_belief("b-1", belief_status="RETRACTED")
            return [{"belief_id": "b-1", "belief_status": "ACTIVE"}]

        graph.clock = lambda: "now"
        neo4j_mirror.mirror_belief("b-1", belief_status="SUSPENDED")
        with patch.object(belief_outbox, "_fetch_all_postgres_beliefs",
                          side_effect=read_before_a_change):
            assert belief_outbox.reconcile_belief_outbox()["failed"] == 0
        assert graph.nodes["b-1"]["belief_status"] == "RETRACTED"

    @pytest.mark.parametrize("before,read,then", [
        (before, read, then) for before in (None, "ACTIVE", "SUSPENDED", "SUPERSEDED", "RETRACTED")
        for read, then in (("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE"), ("ACTIVE", "SUPERSEDED"),
                           ("ACTIVE", "RETRACTED"), ("SUPERSEDED", "RETRACTED"))])
    def test_the_reconciler_leaves_what_was_written_since_it_read(self, graph, before, read, then):
        """Whatever Neo4j said before, a change that comes in between stays."""
        from app.memory import belief_outbox
        from app.subia.belief import neo4j_mirror

        def read_before_a_change() -> list[dict]:
            neo4j_mirror.mirror_belief("b-1", belief_status=then)
            return [{"belief_id": "b-1", "belief_status": read}]

        if before:
            neo4j_mirror.mirror_belief("b-1", belief_status=before)
        with patch.object(belief_outbox, "_fetch_all_postgres_beliefs",
                          side_effect=read_before_a_change):
            assert belief_outbox.reconcile_belief_outbox()["failed"] == 0
        after = graph.nodes["b-1"]["belief_status"]
        assert after == then or after == before     # never what was read too early
        self._reconcile({"b-1": then})
        assert graph.nodes["b-1"]["belief_status"] == then


# ═════════════════════════════════════════════════════════════════════════
# mirror_supersession
# ═════════════════════════════════════════════════════════════════════════

class TestMirrorSupersession:
    def test_writes_edge(self):
        from app.subia.belief import neo4j_mirror

        with _mock_driver() as (_, session):
            ok = neo4j_mirror.mirror_supersession("old-1", "new-1")
        assert ok is True
        cypher, params = session.run.call_args[0]
        assert "MERGE (old:Belief {belief_id: $old_id})" in cypher
        assert "MERGE (new:Belief {belief_id: $new_id})" in cypher
        assert "MERGE (old)-[r:SUPERSEDED_BY]->(new)" in cypher
        assert params == {"old_id": "old-1", "new_id": "new-1"}

    def test_missing_id_returns_false(self):
        from app.subia.belief import neo4j_mirror
        assert neo4j_mirror.mirror_supersession("", "new-1") is False
        assert neo4j_mirror.mirror_supersession("old-1", "") is False
        assert neo4j_mirror.mirror_supersession("", "") is False

    def test_unavailable_neo4j_returns_false(self):
        from app.subia.belief import neo4j_mirror
        neo4j_mirror._reset_for_tests()
        with patch.object(neo4j_mirror, "_get_driver", return_value=None):
            ok = neo4j_mirror.mirror_supersession("a", "b")
        assert ok is False
        neo4j_mirror._reset_for_tests()


# ═════════════════════════════════════════════════════════════════════════
# get_supersession_chain
# ═════════════════════════════════════════════════════════════════════════

class TestGetSupersessionChain:
    def test_returns_chain_in_order(self):
        from app.subia.belief import neo4j_mirror

        chain_payload = [
            {"belief_id": "b-1", "domain": "user_model", "confidence": 0.4, "belief_status": "RETRACTED"},
            {"belief_id": "b-2", "domain": "user_model", "confidence": 0.6, "belief_status": "RETRACTED"},
            {"belief_id": "b-3", "domain": "user_model", "confidence": 0.8, "belief_status": "ACTIVE"},
        ]
        with _mock_driver() as (_, session):
            row = MagicMock()
            row.__getitem__ = MagicMock(return_value=chain_payload)
            row.get = MagicMock(return_value=chain_payload)
            session.run.return_value.single.return_value = row
            result = neo4j_mirror.get_supersession_chain("b-1")
        assert result == chain_payload
        cypher = session.run.call_args[0][0]
        assert "MATCH path = (start:Belief {belief_id: $belief_id})" in cypher
        assert "[:SUPERSEDED_BY*0..20]" in cypher

    def test_no_match_returns_empty(self):
        from app.subia.belief import neo4j_mirror
        with _mock_driver() as (_, session):
            session.run.return_value.single.return_value = None
            result = neo4j_mirror.get_supersession_chain("missing")
        assert result == []

    def test_empty_belief_id(self):
        from app.subia.belief import neo4j_mirror
        assert neo4j_mirror.get_supersession_chain("") == []

    def test_unavailable_neo4j(self):
        from app.subia.belief import neo4j_mirror
        neo4j_mirror._reset_for_tests()
        with patch.object(neo4j_mirror, "_get_driver", return_value=None):
            assert neo4j_mirror.get_supersession_chain("b-1") == []
        neo4j_mirror._reset_for_tests()

    def test_max_depth_threaded_into_query(self):
        from app.subia.belief import neo4j_mirror
        with _mock_driver() as (_, session):
            session.run.return_value.single.return_value = None
            neo4j_mirror.get_supersession_chain("b-1", max_depth=5)
        cypher = session.run.call_args[0][0]
        assert "[:SUPERSEDED_BY*0..5]" in cypher


# ═════════════════════════════════════════════════════════════════════════
# BeliefStore wiring
# ═════════════════════════════════════════════════════════════════════════

class TestBeliefStoreMirrorWiring:
    def test_persist_belief_calls_mirror(self):
        from app.subia.belief.store import BeliefStore, Belief

        store = BeliefStore()
        belief = Belief(content="x", domain="world_model", confidence=0.6)
        with patch("app.control_plane.db.execute",
                   return_value=[{"belief_id": belief.belief_id}]), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief", return_value=True) as m:
            store._persist_belief(belief)
        m.assert_called_once()
        kwargs = m.call_args.kwargs
        assert kwargs["domain"] == "world_model"
        assert kwargs["confidence"] == 0.6
        assert kwargs["belief_status"] == "ACTIVE"

    def test_persist_belief_neo4j_failure_does_not_raise(self):
        """SQL primary path must survive a Neo4j blow-up."""
        from app.subia.belief.store import BeliefStore, Belief

        store = BeliefStore()
        belief = Belief(content="x", domain="world_model", confidence=0.6)
        with patch("app.control_plane.db.execute",
                   return_value=[{"belief_id": belief.belief_id}]), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief",
                   side_effect=RuntimeError("neo4j down")) as m:
            store._persist_belief(belief)  # must not raise
        m.assert_called_once()

    @pytest.mark.parametrize("answer", [None, []])
    def test_a_belief_that_was_not_stored_is_not_mirrored(self, answer):
        """The database did not answer, or it refused the belief."""
        from app.subia.belief.store import BeliefStore, Belief

        with patch("app.control_plane.db.execute", return_value=answer), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief") as m:
            BeliefStore()._persist_belief(
                Belief(content="x", domain="world_model", confidence=0.6))
        m.assert_not_called()

    def test_retract_belief_writes_status_and_supersession(self):
        from app.subia.belief.store import BeliefStore

        store = BeliefStore()
        with patch("app.control_plane.db.execute", return_value=[{"belief_id": "old"}]), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief", return_value=True) as mb, \
             patch("app.subia.belief.neo4j_mirror.mirror_supersession", return_value=True) as ms:
            update = store.retract_belief("old", "stale", replacement_id="new")

        assert update is not None
        mb.assert_called_once_with("old", belief_status="RETRACTED")
        ms.assert_called_once_with("old", "new")

    def test_retract_belief_no_replacement_skips_supersession(self):
        from app.subia.belief.store import BeliefStore

        store = BeliefStore()
        with patch("app.control_plane.db.execute", return_value=[{"belief_id": "old"}]), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief", return_value=True) as mb, \
             patch("app.subia.belief.neo4j_mirror.mirror_supersession", return_value=True) as ms:
            store.retract_belief("old", "stale")
        mb.assert_called_once()
        ms.assert_not_called()

    @pytest.mark.parametrize("answer", [None, []])
    def test_a_retraction_that_was_not_stored_is_not_mirrored(self, answer):
        """The database did not answer, or there is no such belief."""
        from app.subia.belief.store import BeliefStore

        with patch("app.control_plane.db.execute", return_value=answer), \
             patch("app.subia.belief.neo4j_mirror.mirror_belief") as mb, \
             patch("app.subia.belief.neo4j_mirror.mirror_supersession") as ms:
            assert BeliefStore().retract_belief("old", "stale", replacement_id="new") is None
        mb.assert_not_called()
        ms.assert_not_called()

    def test_get_supersession_chain_delegates_to_mirror(self):
        from app.subia.belief.store import BeliefStore
        store = BeliefStore()
        with patch("app.subia.belief.neo4j_mirror.get_supersession_chain",
                   return_value=[{"belief_id": "x"}]) as g:
            result = store.get_supersession_chain("x", max_depth=10)
        g.assert_called_once_with("x", max_depth=10)
        assert result == [{"belief_id": "x"}]

    def test_get_supersession_chain_returns_empty_on_error(self):
        from app.subia.belief.store import BeliefStore
        store = BeliefStore()
        with patch("app.subia.belief.neo4j_mirror.get_supersession_chain",
                   side_effect=RuntimeError("boom")):
            assert store.get_supersession_chain("x") == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
