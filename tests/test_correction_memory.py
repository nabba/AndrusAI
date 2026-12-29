"""A correction from the user is stored, found again, and used only for what
it is about. Regression tests for the memory review of December 2026.

The statements of the belief store run on SQLite here: they use nothing that
differs from PostgreSQL apart from the few words translated below.
"""
from __future__ import annotations

import importlib
import json
import random
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

import app.control_plane.db as db
from app.subia.belief.store import BeliefStore
from app.subia.grounding import evidence, notation
from app.subia.grounding.belief_adapter import (
    GroundedBelief, InMemoryBeliefAdapter, Phase2BeliefAdapter)
from app.subia.grounding.correction import CorrectionCapture
from app.subia.grounding.notation import amounts_in, same_amount
from app.subia.grounding.pipeline import GroundingPipeline, GroundingPipelineConfig
from app.subia.grounding.rewriter import GroundingDecision, not_saved_notice
from app.subia.grounding.source_registry import SourceRegistry

SAID = "Tallink share price was €0.65 on April 14, 2022."
CORRECTION = "actually it's €0.595"
CORRECT = "Tallink share price was €0.595 on April 14, 2022."

# The check decides on plain sentences only. For any other it is as good to ask:
# a wrong figure is then not sent as it is, and a right one not called wrong.
HELD_BACK = (GroundingDecision.BLOCK, GroundingDecision.ESCALATE)
NOT_REFUSED = (GroundingDecision.ALLOW, GroundingDecision.ESCALATE)


def _names_only_what_is_verified(result: Any) -> bool:
    """Whether the €0.595 of CORRECT is only given as what it is."""
    said = result.text.replace("Tallink's share price for 2022-04-14: €0.595", "")
    return "0.595" not in said


class _Table(sqlite3.Connection):
    """Also notes what it is asked, and which locks were taken."""
    asked: list[str]
    locks: list[int]


@pytest.fixture
def beliefs(monkeypatch) -> _Table:
    """The beliefs table, reached through the real statements."""
    con = sqlite3.connect(
        ":memory:", isolation_level=None, check_same_thread=False, factory=_Table)
    con.asked, con.locks = [], []
    con.row_factory = sqlite3.Row
    con.create_function("set_config", 3, lambda *_what: "")
    con.create_function("pg_advisory_xact_lock", 1, con.locks.append)
    con.create_function("clock_timestamp", 0, lambda: "now")
    con.create_function("NOW", 0, lambda: "at the beginning" if con.in_transaction else "now")
    one_at_a_time = threading.RLock()
    con.execute(
        "CREATE TABLE beliefs (belief_id TEXT PRIMARY KEY, content TEXT, "
        "content_embedding TEXT, domain TEXT, confidence REAL, "
        "evidence_sources TEXT, formed_at TEXT, last_validated TEXT, "
        "last_updated TEXT, belief_status TEXT, superseded_by TEXT)")

    def run(query: str, params: tuple = (), fetch: bool = False) -> list[dict]:
        for postgres, sqlite in (("%s::vector", "?"), ("%s", "?")):
            query = query.replace(postgres, sqlite)
        con.asked.append(query)
        values = [p if isinstance(p, (str, float, type(None))) else str(p)
                  for p in params]
        with one_at_a_time:
            rows = [dict(row) for row in con.execute(query, values).fetchall()]
        for row in rows:
            if "evidence_sources" in row:
                row["evidence_sources"] = json.loads(row["evidence_sources"])
        return rows if fetch else []

    @contextmanager
    def transaction() -> Iterator[None]:
        if db._in_transaction.get() is not None:
            yield       # part of the one around it
            return
        within = db._Transaction(con)
        with one_at_a_time:
            run("BEGIN")
            token = db._in_transaction.set(within)
            try:
                yield
            except BaseException:
                run("ROLLBACK")
                raise
            finally:
                db._in_transaction.reset(token)
            run("COMMIT")
        for action in within.after_commit:
            action()

    monkeypatch.setattr(db, "transaction", transaction)
    monkeypatch.setattr(db, "execute_required", run)
    monkeypatch.setattr(db, "execute", run)
    manager = importlib.import_module("app.memory.chromadb_manager")
    monkeypatch.setattr(manager, "embed", lambda _text: [0.1, 0.2])
    monkeypatch.setattr(BeliefStore, "_mirror", staticmethod(lambda _belief: None),
                        raising=False)
    return con


@pytest.fixture
def pipeline(tmp_path) -> Callable[..., GroundingPipeline]:
    """Builds a pipeline on a new belief store, as after a restart."""
    def build(audit: list | None = None) -> GroundingPipeline:
        def note(finding: str, **details: Any) -> None:
            if audit is not None:
                audit.append((finding, details["severity"]))
        return GroundingPipeline(
            belief_adapter=Phase2BeliefAdapter(BeliefStore()),
            source_registry=SourceRegistry(path=tmp_path / "sources.json"),
            narrative_audit_fn=note,
            config=GroundingPipelineConfig(enabled=True),
        )
    return build


def test_a_correction_survives_a_restart(beliefs, pipeline):
    audit: list = []
    assert pipeline(audit).observe_user_message(CORRECTION, prior_response=SAID)
    assert audit and "NOT SAVED" not in audit[0][0]

    later = pipeline()

    wrong = later.check_egress(SAID)
    assert wrong.decision == GroundingDecision.BLOCK and "0.595" in wrong.text
    assert later.check_egress(CORRECT).decision == GroundingDecision.ALLOW


def test_a_correction_is_not_used_for_another_company_or_day(beliefs, pipeline):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    for other in (
        "Nordea share price was €9.10 on April 14, 2022.",
        "Tallink share price was €0.71 on May 2, 2023.",
    ):
        result = pipeline().check_egress(other)
        assert result.decision != GroundingDecision.BLOCK
        assert "0.595" not in result.text


PRICE_QUESTION = "What was the Tallink share price on April 14, 2022?"


@pytest.mark.parametrize("draft", [
    "Nordea was €9.10 on April 14, 2022.",
    "Nordea closed at €9.10 on April 14, 2022.",
    "Nordea on April 14, 2022 closed at €9.10.",
    "Nordea: €9.10 on April 14, 2022.",
    "Nordea at €9.10 on April 14, 2022.",
    "Nordea's shares closed at €9.10 on April 14, 2022.",
    "Hello! Nordea Bank was €9.10 on April 14, 2022.",
    "Nordea is a bank. It was €9.10 on April 14, 2022.",
    "It was €9.10 for Nordea on April 14, 2022.",
    "Unlike the Tallink share price, Nordea was €9.10 on April 14, 2022.",
    "I don't have the Tallink share price. Nordea closed at €9.10 on April 14, 2022.",
    "Tallink's share price is not known. Nordea has one. It was €9.10 on April 14, 2022.",
])
def test_another_company_in_the_answer_is_not_the_one_in_the_question(
        beliefs, pipeline, draft):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    result = pipeline().check_egress(draft, user_message=PRICE_QUESTION)

    assert result.decision == GroundingDecision.ESCALATE
    assert _names_only_what_is_verified(result)


@pytest.mark.parametrize("company", [
    "Apple Inc.", "Apple, Inc.", "Tallink Grupp A.S.", "Enel S.p.A.", "J.P. Morgan",
    "E.ON", "Booking.com", "Warner Bros.", "Tesco p.l.c.", "Tallink Co. Ltd.",
    "U.S. Steel Corp.", "Novo Nordisk A/S",
])
def test_a_dot_in_a_company_name_does_not_end_the_sentence(beliefs, pipeline, company):
    said = f"The {company} share price was €150 on April 14, 2022."

    report = pipeline().observe_user_message("actually it was €145", prior_response=said)

    assert "NOT SAVED" not in str(report)
    is_plain = company not in ("Apple, Inc.", "Tesco p.l.c.", "Novo Nordisk A/S")
    for draft in (said, f"{company}'s share price was €150 on April 14, 2022.",
                  f"On April 14, 2022 the share price of {company} was €150."):
        assert pipeline().check_egress(draft).decision == (
            GroundingDecision.BLOCK if is_plain else GroundingDecision.ESCALATE), draft
        right = draft.replace("€150", "€145")
        assert pipeline().check_egress(right).decision == (
            GroundingDecision.ALLOW if is_plain else GroundingDecision.ESCALATE), right
    other = "The Nordea share price was €150 on April 14, 2022."
    assert pipeline().check_egress(other).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("name", ["Apple Inc.", "Acme Corp."])
def test_a_company_name_can_still_end_a_sentence(name):
    from app.subia.grounding.claims import figures_of

    text = f"I looked at {name} The Nordea share price was €9.10 on April 14, 2022."
    assert [figure.subject for _, figure in figures_of(text)] == ["nordea"]


@pytest.mark.parametrize("figure", [
    "Tallink adjusted closing share price", "adjusted Tallink closing share price",
    "Tallink Grupp's average closing share price", "highest Tallink share price",
    "Tallink share price adjusted for dividends", "unadjusted Tallink share price",
])
def test_an_adjusted_price_is_not_the_price(beliefs, pipeline, figure):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    draft = f"The {figure} was €0.55 on April 14, 2022."

    result = pipeline().check_egress(draft, user_message=f"What was the {figure} on April 14, 2022?")

    assert result.decision == GroundingDecision.ESCALATE
    assert _names_only_what_is_verified(result)


@pytest.mark.parametrize("later", [
    " adjusted for the split", ", adjusted for dividends,", " (unadjusted)",
    " on an adjusted basis", " on average", " adjusted downwards", " adjusted retroactively",
    " on a weighted average basis", ", the 30-day moving average", " (average)",
    " and that is on average", ", but measured on average", ", and that is adjusted",
    ", but prices are adjusted for the split", " with splits adjusted for",
    "; the figure is adjusted for the split", " that is adjusted", " and we have adjusted it",
    ", after volume rose and the price was adjusted", ", with volume up 5%, adjusted for the split",
    " in Helsinki and Tallinn, adjusted for the split", " was adjusted for the split",
    "; the share price is adjusted for splits", " (the share price is an average)",
    ", and Tallink's share price is unadjusted", " – the stock price is net of dividends",
    ", while volume rose, and the price is adjusted for inflation",
])
def test_what_an_amount_is_can_also_follow_it(beliefs, pipeline, later):
    said = f"Tallink share price was €0.30{later} on April 14, 2022."
    assert "NOT SAVED" in _teach(pipeline, SAID, f"actually it's €0.30{later}")[0]
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    result = pipeline().check_egress(said)

    assert result.decision == GroundingDecision.ESCALATE
    assert _names_only_what_is_verified(result)


@pytest.mark.parametrize("answer", [
    "Tallink share price was €0.30 adjusted for the split on April 14, 2022.",
    "Tallink share price was €0.30 (adjusted) on April 14, 2022. Nordea was €9.",
])
def test_a_correction_of_an_adjusted_price_is_not_the_price(beliefs, pipeline, answer):
    for correction in "actually it was €0.40", "No, the price was €0.40":
        assert "NOT SAVED" in _teach(pipeline, answer, correction)[0]
    assert _values(beliefs) == []

    profit = "Tallink profit was €10 million (net) in Q3 2024."
    for correction in "No, the profit was €12 million", "actually it was €12 million":
        assert "NOT SAVED" in _teach(pipeline, profit, correction)[0]
    assert _values(beliefs) == []

    # Said by the user in one sentence, it is clear.
    _teach_again(pipeline, answer, "Actually, the Tallink average share price was €0.60 on April 14, 2022.")
    assert _values(beliefs) == ["€0.60"]
    assert pipeline().check_egress(
        "Tallink share price was €0.60 on April 14, 2022.").decision == GroundingDecision.ESCALATE


def test_what_is_said_twice_or_of_the_next_figure_does_not_matter(beliefs, pipeline):
    for one, repeated in (("adjusted", "adjusted for the split"), ("split-adjusted", "adjusted"),
                          ("split-adjusted", "split-adjusted"), ("adjusted", "split-adjusted")):
        said = f"Tallink {one} share price was {{}} ({repeated}) on April 14, 2022."
        _teach(pipeline, said.format("€0.65"), "actually it's €0.595")
        assert pipeline().check_egress(said.format("€0.65")).decision in HELD_BACK
        assert pipeline().check_egress(said.format("€0.595")).decision in NOT_REFUSED
    split = "Tallink split-adjusted share price was €0.65{} on April 14, 2022.{}"
    for other in (split.format(" (dividend-adjusted)", ""), split.format(" (not adjusted)", ""),
                  split.format("", " The prices are not split-adjusted.")):
        assert pipeline().check_egress(other).decision == GroundingDecision.ESCALATE
        assert "NOT SAVED" in _teach(pipeline, other, "actually it's €0.60")[0]

    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    both = SAID + " Tallink net profit was €10 million in Q3 2024."
    assert "0.595" in pipeline().check_egress(both).text

    for what_else in ("with average volume rising", "and net debt fell", "at gross margins of 5%",
                      "up 3% from the average", "after tax changes", "before interest rates rose",
                      "while adjusted volume increased", "above average", "higher than average",
                      "while trading volume rose on average by 5%", "up 5% on average",
                      "and volume was high on average"):
        said = f"Tallink share price was €0.65 on April 14, 2022, {what_else}."
        assert "0.595" in pipeline().check_egress(said).text


@pytest.mark.parametrize("note", [
    "{} The share price is adjusted for splits.", "{} Prices are adjusted for dividends.",
    "{} Volume was high. The price is an average.", "All prices are adjusted. {}",
    "{} It is adjusted for splits.", "{} Note: Tallink's share price is unadjusted.",
    "{} This is the adjusted share price.", "{} That is the average Tallink price.",
    "This is the adjusted one. {}", "{} This refers to the average price.",
    "{} Based on the adjusted share price.", "{} The source gives the split-adjusted price.",
    "{} This is the median share price.", "{} It is an estimate.", "{} (The opening price.)",
    "{} It is not adjusted for splits but adjusted for dividends.", "{} It is not only adjusted.",
    "{} This adjusted price is lower than expected.", "{} (This is the adjusted share price.)",
    "{} The unadjusted price is not available, so this is the adjusted one.",
    "{} The share price for May 2, 2023 is also adjusted.", "{} Prices until May 2, 2023 are adjusted.",
    "{} The price for May 2, 2023 and April 14, 2022 is adjusted.", "{} The prices are averages.",
    "{} The price for May 2, 2023 and 2022 is adjusted.", "{} The share price was adjusted on May 2, 2023.",
    "{} The figure for May 2, 2023 and earlier is adjusted.", "{} On May 2, 2023 the price was adjusted.",
])
def test_another_sentence_can_say_what_kind_of_price_it_is(beliefs, pipeline, note):
    for correction in "actually it's €0.60", "No, Tallink share price was €0.60 on April 14, 2022.":
        assert "NOT SAVED" in _teach(pipeline, note.format(SAID), correction)[0]
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    for said in SAID, CORRECT:
        assert pipeline().check_egress(note.format(said)).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("source, same", [
    ("according to Nordea's data", True), ("from Nordea's figures", True),
    ("based on Nordea's adjusted data", False), ("in Nordea's split-adjusted figures", False),
])
def test_where_a_price_is_from_does_not_make_it_another_companys(beliefs, pipeline, source, same):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    said = f"Tallink share price was €0.65 {source} on April 14, 2022."

    decision = pipeline().check_egress(said).decision

    assert decision in (HELD_BACK if same else [GroundingDecision.ESCALATE])
    assert same or "NOT SAVED" in _teach(pipeline, said, "actually it's €0.60")[0]


def test_no_answer_makes_the_check_fail(beliefs, pipeline):
    """A check that fails lets the answer through."""
    words = ("Tallink's Nordea Nordea's the it is are not adjusted split-adjusted average net opening"
             " estimated price prices figures data profit according to from of by and which if"
             " ( ) , ; . – 5% Co. AS | __Tallink__ _adjusted_ **price** Acme__Foods").split() + [
                 "share price", "based on", "on average"]
    chosen = random.Random(5)
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    checks = pipeline()
    for _ in range(600):
        said = " ".join([SAID.rstrip("."), *chosen.choices(words, k=chosen.randint(1, 8))])
        result = checks.check_egress(said)
        assert result.decision in (GroundingDecision.BLOCK, GroundingDecision.ESCALATE), said


@pytest.mark.parametrize("mark", ["**{}**", "__{}__", "_{}_", "`{}`", "<b>{}</b>", "[{}](https://a.b/c_d)"])
def test_marks_change_nothing(beliefs, pipeline, mark):
    _teach(pipeline, SAID, "actually it's €0.60")
    for form in "{} {} was {} on {}.", "| {} | {} | {} | {} |", "- {} {}: {} ({})":
        for price, decision in ("€0.65", GroundingDecision.BLOCK), ("€0.60", GroundingDecision.ALLOW):
            words = ["Tallink", "share price", price, "April 14, 2022"]
            for marked in [*([word] for word in words), words]:
                said = form.format(*(mark.format(word) if word in marked else word for word in words))
                is_plain = not said.startswith("|")
                assert pipeline().check_egress(said).decision == (
                    decision if is_plain else GroundingDecision.ESCALATE), said


@pytest.mark.parametrize("mark", ["**{}**", "_{}_", '"{}"', "'{}'", "“{}”", "({})", "[{}](https://a.b)"])
def test_a_marked_kind_of_price_is_still_one(beliefs, pipeline, mark):
    _teach(pipeline, SAID, "actually it's €0.60")
    kind = mark.format("adjusted")
    for said in f"Tallink {kind} share price was €0.65 on April 14, 2022.", f"{SAID} The price is {kind}.":
        assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE, said
        assert "NOT SAVED" in _teach(pipeline, said, "actually it was €0.62")[0] or (
            "adjusted@tallink" in list(beliefs.execute("SELECT content FROM beliefs"))[-1]["content"])


@pytest.mark.parametrize("said, clear", [
    ("Tallink share price, adjusted for splits, was", False), ("On average, Tallink share price was", False),
    ("The share price of Tallink (split-adjusted) was", False), ("Tallink (adjusted) share price was", False),
    ("Tallink's average/closing share price was", False), ("Tallink share price (median) was", False),
    ("Tallink (adjusted for splits) share price was", False),
    ("While volume was adjusted, Tallink share price was", True),
    ("Tallink share price (not adjusted) was", True), ("Net debt fell, and Tallink share price was", True),
])
def test_words_before_a_price_can_say_what_kind_it_is(beliefs, pipeline, said, clear):
    said += " €0.65 on April 14, 2022."
    _teach(pipeline, SAID, "actually it's €0.60")
    assert pipeline().check_egress(said).decision in (
        HELD_BACK if clear else [GroundingDecision.ESCALATE])

    _teach(pipeline, said, "actually it's €0.62")
    assert clear or "€0.60" in _values(beliefs)


def test_a_note_about_the_first_of_two_prices_is_not_about_the_second(beliefs, pipeline):
    said = ("Porsche SE share price was €60, adjusted for the split, on April 14, 2022; "
            "Tallink share price was €0.65 on April 14, 2022.")
    _teach_again(pipeline, said, "No, the Tallink share price was €0.60 on April 14, 2022.")
    assert _values(beliefs) == ["€0.60"]


@pytest.mark.parametrize("text", ["€5* 100 shares", "2**3", "1_000", "€0.65*1.2"])
def test_marks_between_numbers_stay(text):
    from app.subia.grounding.claims import without_marks

    assert without_marks(text) == text


@pytest.mark.parametrize("note", [
    "The net profit is adjusted for one-offs.", "Tallink's profit was normalised.",
    "All numbers are adjusted.", "Quoted net profit is adjusted.",
])
def test_a_note_can_be_about_a_profit(beliefs, pipeline, note):
    said = "Tallink net profit was {} in Q3 2024."
    _teach(pipeline, said.format("€11 million"), "actually it was €12 million")
    for correction in "actually it was €13 million", "No, the net profit was €13 million":
        assert "NOT SAVED" in _teach(pipeline, f"{said.format('€10 million')} {note}", correction)[0]
    assert _values(beliefs) == ["€12 million"]
    assert pipeline().check_egress(
        f"{said.format('€10 million')} {note}").decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("kind", ["split-adjusted", "volume-weighted", "median", "intraday"])
def test_another_kind_of_price_is_not_the_price(beliefs, pipeline, kind):
    for said in (f"The {kind} Tallink share price was €0.65 on April 14, 2022.",
                 f"Tallink's {kind} share price was €0.65 on April 14, 2022."):
        _teach(pipeline, said, "actually it's €0.60")
        assert pipeline().check_egress(said).decision in HELD_BACK
        assert pipeline().check_egress(SAID).decision == GroundingDecision.ESCALATE
        assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("note", [
    "{} Volume was adjusted for the season.", "{} The share price of Nordea is adjusted.",
    "{} Net debt fell on average.", "Volume (adjusted) was high. {}",
    "{} Nordea's revenue rose (it was adjusted for one-offs).",
    "{} The price is not adjusted for splits.", "{} It isn't an average.",
    "{} This is not the median price.", "{} The price is expected to rise.",
    "{} This was the highest price of the year.", "{} The target price is not known.",
    "{} Nordea share prices are adjusted.", "{} The figures of Nordea are adjusted.",
    "{} Passenger numbers were adjusted.", "{} The average price would be different.",
    "{} The split-adjusted share price is not available.", "{} We don't have the adjusted price.",
    "The adjusted share price is unknown. {}", "{} There is no median price.",
    "{} The share price for May 2, 2023 is adjusted.", "{} The 2023 prices are averages.",
    "{} For May 2, 2023, the price is adjusted.", "{} The price on June 5, 2023 was adjusted.",
    "The one for May 2, 2023 and June 5, 2025 is split-adjusted. {}",
    "{} The share price for yesterday is adjusted.", "{} Today's price is an average.",
    "{} The current share price is adjusted.",
])
def test_a_note_about_something_else_changes_nothing(beliefs, pipeline, note):
    _teach_again(
        pipeline, note.format(SAID), "No, Tallink share price was €0.595 on April 14, 2022.")
    assert _values(beliefs) == ["€0.595"]


@pytest.mark.parametrize("note", [
    "Yesterday the share price was adjusted.", "The share price is adjusted today.",
    "The share price is currently adjusted.", "The share price for last week is adjusted.",
    "The share price is now an average.", "The share price was adjusted last week.", "The price is split-adjusted because of the split.",
    "The prices until yesterday are adjusted.", "The current one is adjusted as well.",
])
def test_when_a_price_was_adjusted_is_not_its_day(beliefs, pipeline, note):
    assert "NOT SAVED" in _teach(pipeline, f"{SAID} {note}", "actually it's €0.595")[0]
    _teach(pipeline, SAID, "actually it's €0.595")
    assert pipeline().check_egress(f"{SAID} {note}").decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("period, other, clear", [
    ("Q3 2024", "H1 2024", True), ("Q3 2024", "Q2 2024", True), ("H2 2024", "Q1 2024", True),
    ("Q3 2024", "H2 2024", False), ("H1 2024", "Q2 2024", False), ("Q3 2024", "2024", False),
    ("Q3 2024", "May 2024", False),     # a business year can begin in any month
])
def test_a_note_about_another_part_of_the_year_changes_nothing(beliefs, pipeline, period, other, clear):
    said = f"Tallink net profit was €10 million in {period}. The net profit for {other} is adjusted."
    assert clear or "NOT SAVED" in _teach(pipeline, said, "actually it was €12 million")[0]


def test_a_belief_that_is_seen_late_is_still_indexed(monkeypatch, tmp_path):
    """It has its time before others can see it. A newer one is seen first."""
    from app.memory import belief_outbox as outbox

    now, seen, stored = [1000.0], ["newer"], []
    rows = [{"belief_id": name, "content": name, "domain": "", "confidence": 0.9,
             "belief_status": "ACTIVE", "last_updated_ts": at}
            for name, at in (("older", 990.0), ("newer", 995.0))]
    monkeypatch.setattr(outbox, "_WATERMARK_PATH", tmp_path / "watermark.json")
    monkeypatch.setattr(outbox.time, "time", lambda: now[0])
    monkeypatch.setattr(outbox, "_fetch_unsynced_beliefs", lambda since: [
        row for row in rows if row["belief_id"] in seen and row["last_updated_ts"] > since])
    monkeypatch.setattr(importlib.import_module("app.memory.chromadb_manager"), "store",
                        lambda _where, text, _labels: stored.append(text))

    outbox.sync_new_beliefs_to_chromadb()
    seen.append("older")
    now[0] += 300
    outbox.sync_new_beliefs_to_chromadb()
    outbox.sync_new_beliefs_to_chromadb()

    assert stored == ["older", "newer"]


@pytest.mark.parametrize("name", ["Porsche_AG", "**Porsche**_AG", "_Porsche AG_", "Porsche (AG)"])
def test_the_form_of_a_company_is_read_after_any_mark(beliefs, pipeline, name):
    said = "{} share price was €85 on April 14, 2022."
    _teach(pipeline, said.format("Porsche SE"), "actually it's €60")
    _teach(pipeline, said.format(name), "actually it was €86")

    is_plain = name in ("Porsche_AG", "_Porsche AG_")
    assert sorted(_values(beliefs)) == (["€60", "€86"] if is_plain else ["€60"])


@pytest.mark.parametrize("kind", ["volume-weighted", "weighted", "opening", "underlying", "comparable", "estimated"])
@pytest.mark.parametrize("form", [
    "{price} ({kind}) {day}", "{price} {day} ({kind})", "{price}, {kind}, {day}", "{price} {day} – {kind}",
    "{price} {day}, on a {kind} basis", "({kind}) {price} {day}", "{price} {day}. The price is {kind}",
])
def test_a_kind_can_stand_after_the_amount(beliefs, pipeline, kind, form):
    said = f"Tallink share price was {form.format(price='€0.65', kind=kind, day='on April 14, 2022')}."
    _teach(pipeline, SAID, "actually it's €0.60")
    assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE

    _teach(pipeline, said, "actually it's €0.62")
    assert "€0.60" in _values(beliefs)


@pytest.mark.parametrize("other", [
    "net profit per share", "net profit margin", "net profit target", "net profit forecast", "net profit growth"])
@pytest.mark.parametrize("note", ["The {} is adjusted.", "The {} is an average.", "Tallink's {} is not adjusted."])
def test_a_note_about_a_figure_that_shares_a_word_changes_nothing(beliefs, pipeline, other, note):
    said = "Tallink net profit was €10 million in Q3 2024. "
    _teach(pipeline, said, "actually it was €12 million")
    assert pipeline().check_egress(said + note.format(other)).decision in HELD_BACK

    _teach(pipeline, said + note.format(other), "actually it was €13 million")
    assert _values(beliefs) in (["€12 million"], ["€13 million"])


@pytest.mark.parametrize("note", [
    "The net profit is adjusted.", "The net profit is an average.", "This is the net profit target.",
    "That is only a net profit forecast.", "This is the net profit guidance."])
def test_a_note_about_the_profit_itself_makes_it_unclear(beliefs, pipeline, note):
    said = "Tallink net profit was €10 million in Q3 2024. "
    _teach(pipeline, said, "actually it was €12 million")
    assert pipeline().check_egress(said + note).decision == GroundingDecision.ESCALATE


def test_a_note_about_the_total_is_not_about_the_figure_per_share(beliefs, pipeline):
    said = "Tallink net profit was €0.20 per share in Q3 2024. "
    _teach(pipeline, said, "actually it was €0.22 per share")
    for note, right in (("The total net profit is adjusted.", HELD_BACK),
                           ("The net profit per share is adjusted.", [GroundingDecision.ESCALATE]),
                           ("The net profit is adjusted.", [GroundingDecision.ESCALATE])):
        assert pipeline().check_egress(said + note).decision in right, note


def test_an_adjusted_price_target_says_nothing_of_the_price(beliefs, pipeline):
    _teach(pipeline, SAID, "actually it's €0.60")
    for other in "price target", "target price", "share price target":
        assert pipeline().check_egress(
            f"{SAID} The {other} was adjusted.").decision in HELD_BACK, other


@pytest.mark.parametrize("kind", [
    "excluding one-offs", "before exceptional items", "from continuing operations", "preliminary",
    "pro forma", "projected", "non-GAAP", "like-for-like", "core"])
@pytest.mark.parametrize("form", [
    "Tallink net profit was €10 million in Q3 2024 ({}).", "Tallink net profit was €10 million, {}, in Q3 2024.",
    "Tallink net profit ({}) was €10 million in Q3 2024."])
def test_a_profit_that_leaves_something_out_is_another(beliefs, pipeline, kind, form):
    _teach(pipeline, "Tallink net profit was €10 million in Q3 2024.", "actually it was €12 million")
    assert pipeline().check_egress(form.format(kind)).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("name", [
    "Core Scientific", "Organic Valley", "Planned Systems", "Acme Core", "Core & Main", "Median Technologies",
    "Median AB", "Weighted Labs", "Intraday Labs", "HERE Technologies", "Note AB", "All Nippon Airways",
    "Using Labs", "United Airlines"])
def test_a_company_named_like_a_kind_has_one_key(beliefs, pipeline, name):
    said = f"{name} share price was €80 on April 14, 2022."
    _teach(pipeline, said, "actually it's €90")
    for same in (said, f"The share price of {name} was €80 on April 14, 2022.",
                 f"{name}'s share price was €80 on April 14, 2022."):
        assert pipeline().check_egress(same).decision == (
            GroundingDecision.ESCALATE if name in ("Median AB", "All Nippon Airways")
            else GroundingDecision.BLOCK), same


@pytest.mark.parametrize("name, saved", [
    ("Note AB", "note"), ("HERE Technologies", "here_technologies"),
    ("Median Technologies", "median_technologies"), ("Core & Main", "core_main"),
    ("Intraday Labs", "intraday_labs"), ("Tallink Grupp AS", "tallink"), ("S&P Global", "s_p_global"),
])
def test_a_company_has_one_name_wherever_it_stands(name, saved):
    from app.subia.grounding.claims import figures_of

    for said in (f"{name} share price", f"{name}'s share price", f"The share price of {name}"):
        [(_, figure)] = figures_of(f"{said} was €80 on April 14, 2022.")
        assert (figure.subject, figure.is_sure) == (saved, True)


@pytest.mark.parametrize("name", ["Median Technologies", "Core Scientific", "All Nippon Airways", "United Airlines"])
def test_a_note_is_read_beside_such_a_name(beliefs, pipeline, name):
    said = f"{name} share price was €80 on April 14, 2022."
    _teach(pipeline, said, "actually it's €90")
    for note, right in ((f"{name} share prices are adjusted.", [GroundingDecision.ESCALATE]),
                           ("The price is a median.", [GroundingDecision.ESCALATE]),
                           ("All share prices are adjusted.", [GroundingDecision.ESCALATE]),
                           ("Nordea share prices are adjusted.", HELD_BACK),
                           (f"{name} grew quickly.", HELD_BACK)):
        assert pipeline().check_egress(f"{said} {note}").decision in right, note


@pytest.mark.parametrize("detail", ["{}", "{} per share", "{} before tax", "record {} per share"])
def test_the_same_detail_does_not_make_it_the_same_figure(beliefs, pipeline, detail):
    was, is_now = ("€0.20", "€0.22") if "share" in detail else ("€10 million", "€12 million")
    said = f"Tallink {detail.format('net profit')} was {was} in Q3 2024."
    _teach(pipeline, said, f"actually it was {is_now}")
    for note in "The {} is adjusted.", "Tallink's {} is an average.", "This year the {} was adjusted.":
        for other in "revenue", "EBITDA", "operating profit":
            assert pipeline().check_egress(
                f"{said} {note.format(detail.format(other))}").decision in HELD_BACK, (note, other)
        assert pipeline().check_egress(
            f"{said} {note.format(detail.format('net profit'))}").decision == GroundingDecision.ESCALATE, note


@pytest.mark.parametrize("figure,was,is_now,day", [
    ("Tallink Grupp AS share price", "€80", "€85", "on April 14, 2022"),
    ("Core Scientific average share price", "€80", "€85", "on April 14, 2022"),
    ("Porsche AG net profit", "€10 million", "€12 million", "in Q3 2024"),
    ("Tallink net profit per share", "€0.20", "€0.22", "in H1 2024")])
def test_a_correction_after_the_question_is_of_the_same_day(beliefs, pipeline, figure, was, is_now, day):
    said = f"{figure} was {was} {day}."
    asked = pipeline().check_egress(said)
    assert asked.decision == GroundingDecision.ESCALATE
    _teach(pipeline, asked.text, f"actually it was {is_now}")

    assert _values(beliefs) == [is_now]
    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK


def test_the_reply_says_which_company_of_a_name_it_is(beliefs, pipeline):
    """The question back and the refusal both name it, also when another is known."""
    _teach(pipeline, "Porsche SE share price was €60 on April 14, 2022.", "actually it was €65")
    said = "Porsche AG share price was €80 on April 14, 2022."
    for decision, value in (GroundingDecision.ESCALATE, "€85"), (GroundingDecision.BLOCK, "€90"):
        reply = pipeline().check_egress(said)
        assert reply.decision == decision and "Porsche AG" in reply.text
        _teach(pipeline, reply.text, f"no, actually it was {value}")
        assert sorted(_values(beliefs)) == ["€65", value]
    assert pipeline().check_egress(said.replace("80", "90")).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("said", [
    "Tallink share price was €80 on April 14, 2022.", *(
        f"Tallink revenue was €80 {when}." for when in ("in Q3 2024", "in H1 2024", "in March 2024", "in 2023"))])
def test_a_correction_after_a_refusal_is_of_the_same_day(beliefs, pipeline, said):
    _teach(pipeline, said, "actually it was €85")
    refused = pipeline().check_egress(f"{said} (Source: Nasdaq)")
    assert refused.decision == GroundingDecision.BLOCK
    _teach(pipeline, refused.text, "no, actually it was €90")
    assert pipeline().check_egress(said.replace("80", "90")).decision == GroundingDecision.ALLOW
    assert _values(beliefs) == ["€90"]


@pytest.mark.parametrize("measure", ["share price", "average share price", "adjusted share price",
                                     "adjusted average share price", "median share price"])
@pytest.mark.parametrize("known", [True, False])
def test_a_correction_after_an_unclear_figure_is_not_saved(beliefs, pipeline, measure, known):
    said = f"Tallink {measure} was €80 on April 14, 2022."
    if known:
        _teach(pipeline, said, "actually it was €85")
    asked = pipeline().check_egress(f"{said} The price is preliminary.")
    assert asked.decision == GroundingDecision.ESCALATE
    _teach(pipeline, asked.text, "actually it was €90")
    is_plain = measure != "median share price"
    assert _values(beliefs) == ["€85"] * (known and is_plain)


@pytest.mark.parametrize("other", [
    "according to Porsche SE", "while Porsche SE fell", "(source: Porsche SE)", "unlike Porsche SE"])
def test_another_company_of_the_name_in_the_sentence_does_not_say_whose_it_is(beliefs, pipeline, other):
    for form, value in ("AG", "€85"), ("SE", "€65"):
        _teach(pipeline, f"Porsche {form} share price was €80 on April 14, 2022.", f"actually it was {value}")
    asked = "What was the Porsche AG share price on April 14, 2022?"
    for said in ("Porsche share price was {} on April 14, 2022, {}.", "It closed at {} on April 14, 2022, {}."):
        for value in "€80", "€65":
            assert pipeline().check_egress(
                said.format(value, other), user_message=asked).decision == GroundingDecision.ESCALATE
    said = "The share price of Porsche AG was {} on April 14, 2022, {}."
    assert pipeline().check_egress(said.format("€85", other)).decision in NOT_REFUSED
    refused = pipeline().check_egress(said.format("€65", other))
    assert refused.decision in HELD_BACK and "€85" in refused.text


@pytest.mark.parametrize("kind", ["Core", "Preliminary", "Underlying", "Pro forma", "Adjusted"])
def test_a_kind_at_the_start_of_a_sentence_is_no_name(beliefs, pipeline, kind):
    _teach(pipeline, "Tallink net profit was €10 million in Q3 2024.", "actually it was €12 million")
    said = f"{kind} net profit of Tallink was €10 million in Q3 2024."
    assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE

    _teach(pipeline, said, "actually it was €9 million")
    assert pipeline().check_egress(
        "Tallink net profit was €12 million in Q3 2024.").decision == GroundingDecision.ALLOW
    assert pipeline().check_egress(said).decision == (
        GroundingDecision.BLOCK if kind == "Adjusted" else GroundingDecision.ESCALATE)


def test_a_kind_alone_names_no_company(beliefs, pipeline):
    _teach(pipeline, "Preliminary net profit was €10 million in Q3 2024.", "actually it was €12 million")
    assert _values(beliefs) == []


@pytest.mark.parametrize("rest", [
    "and is expected to rise", "as expected", "better than expected", "in line with consensus",
    "opening the way for growth", "and underlying demand was strong",
])
def test_such_words_about_something_else_change_nothing(beliefs, pipeline, rest):
    _teach(pipeline, SAID, "actually it's €0.60")
    said = f"Tallink share price was €0.65 on April 14, 2022, {rest}."
    assert pipeline().check_egress(said).decision in HELD_BACK


@pytest.mark.parametrize("words", [
    "adjusted ", "Adjusted ", "un-adjusted ", "all the ", "before tax ", "Tallink ", "Tallink of ", "share price ",
    "Tallink's share price was ", "on April 14, 2022 ", "€5 ", "Bank of the ", "according to Reuters ", "Hi! "])
def test_a_long_row_of_such_words_takes_no_time(words):
    from app.subia.grounding.claims import extract_claims

    began = time.process_time()
    extract_claims(words * 600 + "was €5.", words * 600)
    assert time.process_time() - began < 5


def test_a_belief_gets_its_time_when_the_table_is_locked():
    """NOW() is when the transaction began, and the gateway's clock is another one."""
    from app.subia.belief import store

    text = Path(store.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"INSERT INTO beliefs", text)) == 2 == len(
        re.findall(r"%s, clock_timestamp\(\), %s\)", text))
    assert set(re.findall(r"last_updated = ([^,\n]+)", text)) == {"clock_timestamp()"}


@pytest.mark.parametrize("is_free", [True, False])
def test_the_index_reads_no_beliefs_while_some_are_saved(monkeypatch, caplog, is_free):
    from app.memory import belief_outbox as outbox

    class InUse(Exception):
        pgcode = "55P03"

    class Reader:
        asked: list[tuple] = []

        def __enter__(self) -> Reader:
            return self

        def __exit__(self, *_error: Any) -> None:
            pass

        def execute(self, query: str, params: tuple = ()) -> None:
            self.asked.append(query)
            if "LOCK" in query and not is_free:
                raise InUse

        def fetchall(self) -> list[tuple]:
            return [("id", "a belief", "", 0.9, "ACTIVE", 7.0)]

    reader = Reader()
    monkeypatch.setattr("psycopg2.connect", lambda _url: SimpleNamespace(
        cursor=lambda: reader, close=lambda: None))
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(mem0_postgres_url="here"))

    assert [row["belief_id"] for row in outbox._fetch_unsynced_beliefs(0.0)] == ["id"] * is_free
    assert reader.asked[0] == "LOCK TABLE beliefs IN SHARE MODE NOWAIT"
    assert len(reader.asked) == 1 + is_free and not caplog.records


@pytest.mark.parametrize("one, other, same", [
    ("Acme Corp", "Acme Co. Ltd.", False), ("Acme Corp", "Acme Company Limited", False),
    ("Acme Corp", "Acme Co", False), ("Acme Corp", "Acme Stock Co., Ltd.", False),
    ("Acme Corp", "Acme (Holdings) Ltd", False), ("Acme AG", "Acme & Co. KG", False),
    ("Acme Ltd", "Acme Co. Ltd.", True), ("Acme Company", "Acme Co.", True),
    ("Acme Co. Ltd.", "Acme & Co. KG", False), ("Acme Co. Ltd.", "Acme Co. Inc.", False),
    ("Acme GmbH", "Acme GmbH & Co. KG", False), ("Acme GmbH & Co. KG", "Acme KG", True),
    ("Acme Co.", "Acme Co. Ltd.", True),
    ("Acme Corp", "Acme company", None),
    ("SoftBank Corp.", "SoftBank Group", False), ("SoftBank Group", "SoftBank Corp.", False),
    ("Porsche AG", "Porsche SE", False), ("Tallink Grupp AS", "Tallink", True),
    ("Tallink", "Tallink Grupp", True), ("Tallink Grupp", "Tallink Group AS", True),
    ("Apple Inc.", "Apple", True), ("SoftBank Group Corp.", "SoftBank Corp.", False),
    ("SoftBank Corp.", "SoftBank Group Corp.", False), ("Acme Group", "Acme Holding", False),
    ("Acme Corp", "Acme limited", False), ("Acme limited", "Acme Ltd", None),
    ("Acme Corp", "Acme holdings", False), ("Acme AG", "Acme as", False),
    ("SoftBank Group Corp.", "SoftBank Group", True),
])
def test_a_group_is_not_the_company_that_it_owns(beliefs, pipeline, one, other, same):
    """Most companies are called with and without "Group". None: it is not clear,
    as the form of a company is written with a capital."""
    price = "{} share price was {} on April 14, 2022."
    _teach(pipeline, price.format(one, "€200"), "actually it's €210")

    wrong, right = (pipeline().check_egress(price.format(other, value))
                    for value in ("€8000", "€210"))

    if same:
        assert (wrong.decision, right.decision) == (
            GroundingDecision.BLOCK, GroundingDecision.ALLOW)
    else:
        assert wrong.decision == right.decision == GroundingDecision.ESCALATE
        assert same is None or "€210" not in wrong.text


PRICE = "{} share price was {} on April 14, 2022."


@pytest.fixture(params=["database", "memory"])
def either_pipeline(request, beliefs, pipeline) -> Callable[..., GroundingPipeline]:
    """On the real belief store, and on the stand-in for it."""
    in_memory = InMemoryBeliefAdapter()

    def build(audit: list | None = None) -> GroundingPipeline:
        built = pipeline(audit)
        if request.param == "memory":
            built.beliefs = built.capture._beliefs = in_memory
        return built
    return build


def test_two_companies_of_one_name_each_keep_their_correction(either_pipeline, monkeypatch):
    monkeypatch.setattr(notation, "today", lambda: date(2026, 4, 20))

    def price(company: str, value: str) -> GroundingDecision:
        return either_pipeline().check_egress(PRICE.format(company, value)).decision

    _teach(either_pipeline, PRICE.format("Porsche AG", "€80"), "actually it's €85")
    _teach(either_pipeline, PRICE.format("Porsche SE", "€60"), "actually it's €65")
    _teach(either_pipeline, PRICE.format("Porsche SE", "€65"), "actually it's €66")

    assert price("Porsche AG", "€85") == price("Porsche SE", "€66") == GroundingDecision.ALLOW
    assert price("Porsche AG", "€66") == price("Porsche SE", "€85") == GroundingDecision.BLOCK
    assert price("Porsche SE", "€65") == GroundingDecision.BLOCK

    # Without "AG" or "SE" it is either.
    assert price("Porsche", "€85") == price("Porsche", "€70") == GroundingDecision.ESCALATE
    for company, value, blocked in ("Porsche AG", "€85", False), ("Porsche SE", "€85", True), (
            "Porsche", "€85", False), ("Porsche", "€70", False):
        decision = either_pipeline().check_egress(
            f"{company} share price was {value} four years ago.").decision
        assert decision in HELD_BACK if blocked else decision != GroundingDecision.BLOCK
    finding = _teach(either_pipeline, PRICE.format("Porsche", "€70"), "actually it's €71")[0]
    assert "NOT SAVED" in finding and "several companies" in finding
    assert price("Porsche AG", "€85") == price("Porsche SE", "€66") == GroundingDecision.ALLOW


def test_a_correction_without_the_form_is_of_the_company_that_is_known(either_pipeline):
    _teach(either_pipeline, PRICE.format("Porsche AG", "€80"), "actually it's €85")
    _teach(either_pipeline, PRICE.format("Porsche", "€85"), "actually it's €86")

    other = either_pipeline().check_egress(PRICE.format("Porsche SE", "€60"))
    assert other.decision == GroundingDecision.ESCALATE and "€86" not in other.text

    _teach(either_pipeline, PRICE.format("Porsche SE", "€60"), "actually it's €65")
    for company, value in ("Porsche AG", "€86"), ("Porsche SE", "€65"):
        assert either_pipeline().check_egress(
            PRICE.format(company, value)).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("message", [
    "Actually it was €86. Show me Porsche SE.", "no, €86. What was it on May 2, 2023?",
    "Show me the Porsche SE share price. No, it was €86.", "Actually it was €86. How about today?",
])
def test_what_else_the_user_asks_for_is_not_what_they_correct(either_pipeline, message):
    _teach(either_pipeline, PRICE.format("Porsche SE", "€60"), "actually it's €65")
    said = PRICE.format("Porsche AG", "€80")

    either_pipeline().observe_user_message(message, prior_response=said)

    assert either_pipeline().check_egress(said).decision in HELD_BACK
    assert either_pipeline().check_egress(
        PRICE.format("Porsche SE", "€65")).decision == GroundingDecision.ALLOW


def test_a_kind_said_far_before_the_figure_is_not_overlooked(beliefs, pipeline):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    said = "Adjusted " + "grupp " * 80 + SAID.replace("€0.65", "{}")

    for value in "€0.595", "€0.65":
        assert pipeline().check_egress(
            said.format(value)).decision == GroundingDecision.ESCALATE
    assert "NOT SAVED" in _teach(pipeline, said.format("€0.65"), "actually it's €0.60")[0]


@pytest.mark.parametrize("row", [
    "consolidated " * 34, "Consolidated " * 34, "last reported closing " * 20, "old  " * 90])
def test_a_long_row_of_words_makes_it_unclear(beliefs, pipeline, row):
    """The company, or the kind of figure, stands before all of them."""
    _teach(pipeline, SAID, CORRECTION)
    for said in SAID, CORRECT:
        said = said.replace("share price", f"{row}share price")
        assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE

    _teach(pipeline, f"Adjusted {row}{SAID}", "actually it's €0.60")
    assert _values(beliefs) == ["€0.595"]


@pytest.mark.parametrize("note, is_of_it", [
    ("The average daily trading volume was adjusted.", False),
    ("The average daily volume is adjusted for splits.", False),
    ("Average trading volume was adjusted.", False),
    ("The average passenger number was adjusted.", False),
    ("The daily trading volume was adjusted.", False),
    ("The average is adjusted.", True), ("Averages are adjusted.", True),
    ("The average used here is adjusted.", True), ("The average of the day was adjusted.", True),
    ("The average, adjusted for splits, is shown.", True), ("It is a daily average.", True),
    ("The average daily price is adjusted.", True), ("It was the average daily close.", True),
    ("It had an adjusted daily volume of 2 million.", False),
    ("It is adjusted daily.", True), ("It is adjusted daily for splits.", True),
])
def test_an_average_of_something_else_is_not_the_price(beliefs, pipeline, note, is_of_it):
    noted = _teach(pipeline, f"{SAID} {note}", CORRECTION)[0]
    assert "NOT SAVED" in noted or not is_of_it

    _teach(pipeline, SAID, CORRECTION)
    assert pipeline().check_egress(f"{CORRECT} {note}").decision in (
        [GroundingDecision.ESCALATE] if is_of_it else NOT_REFUSED)


def test_the_store_in_memory_can_be_read_while_it_grows(monkeypatch):
    store = InMemoryBeliefAdapter()
    for day in "2022-04-14", "2022-04-15":
        store.upsert(f"share_price@tallink::{day}", "€0.595", [])
    is_of = GroundedBelief.is_of

    def meanwhile(belief: GroundedBelief, subject: str) -> bool:
        store.upsert("share_price@nordea::2022-04-14", "€9", [])
        return is_of(belief, subject)

    monkeypatch.setattr(GroundedBelief, "is_of", meanwhile)
    assert len(store.find_all_of("tallink")) == 2


@pytest.mark.parametrize("known", [None, "Porsche", "Porsche AG"])
@pytest.mark.parametrize("first, second, left", [
    ("Porsche", "Porsche AG", {"ag": "€86"}), ("Porsche AG", "Porsche", {"ag": "€86"}),
    ("Porsche AG", "Porsche AG", {"ag": "€86"}),
    ("Porsche AG", "Porsche SE", {"ag": "€71", "se": "€86"}),
    ("Porsche SE", "Porsche AG", {"se": "€71", "ag": "€86"}),
])
def test_corrections_of_one_company_wait_for_each_other(
        either_pipeline, monkeypatch, known, first, second, left):
    """While a user corrects "Porsche", another one corrects "Porsche AG"."""
    if known:
        _teach(either_pipeline, PRICE.format(known, "€80"), "actually it's €81")
    look, others = evidence.what_is_known, []

    def looks(*what: Any) -> Any:
        found = look(*what)
        if not others:
            others.append(threading.Thread(target=lambda: _teach(
                either_pipeline, PRICE.format(second, "€80"), "actually it's €86")))
            others[0].start()
            others[0].join(0.05)
            assert others[0].is_alive()
        return found

    monkeypatch.setattr(evidence, "what_is_known", looks)
    either_pipeline().observe_user_message(
        "actually it's €71", prior_response=PRICE.format(first, "€70"))
    others[0].join(5)

    kept = {belief.form: belief.value for belief in
            either_pipeline().beliefs.find_all_of("porsche") if belief.form}
    if known == "Porsche AG" and "ag" not in left:
        left = {**left, "ag": "€81"}
    assert kept == left


@pytest.mark.parametrize("first, second, of_ag, saved", [
    ("Porsche", "Porsche SE", "€71", [True, True]),
    ("Porsche SE", "Porsche", "€85", [True, False]),
])
def test_a_company_can_turn_unclear_while_others_correct_it(
        either_pipeline, first, second, of_ag, saved):
    _teach(either_pipeline, PRICE.format("Porsche AG", "€80"), "actually it's €85")
    said = [_teach(either_pipeline, PRICE.format(company, "€70"), "actually it's €71")[0]
            for company in (first, second)]

    assert ["NOT SAVED" not in finding for finding in said] == saved
    assert either_pipeline().check_egress(
        PRICE.format("Porsche AG", of_ag)).decision == GroundingDecision.ALLOW
    assert either_pipeline().check_egress(
        PRICE.format("Porsche SE", "€71")).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("known, value, right", [
    ({"AG": "€85", "SE": "€65"}, "€85", [GroundingDecision.ESCALATE]),
    ({"AG": "€85", "SE": "€65"}, "€65", [GroundingDecision.ESCALATE]),
    ({"AG": "€85"}, "€85", [GroundingDecision.ESCALATE]),
    ({"AG": "€85"}, "€70", [GroundingDecision.ESCALATE]),
    ({"SE": "€65"}, "€65", NOT_REFUSED),
    ({"SE": "€65"}, "€70", HELD_BACK),
])
def test_what_else_is_said_of_a_company_does_not_tell_whose_price_it_is(
    either_pipeline, known, value, right,
):
    for form, price in known.items():
        _teach(either_pipeline, PRICE.format(f"Porsche {form}", "€80"), f"actually it's {price}")
    price, other = PRICE.format("Porsche", value), "Porsche SE is a holding company."

    for draft, question in ((f"{price} {other}", ""), (f"{other} {price}", ""),
                            (price, "Is Porsche SE a holding? What was the price?")):
        assert either_pipeline().check_egress(
            draft, user_message=question).decision in right


@pytest.mark.parametrize("known, other", [
    ("Acme AB", "AS Acme"), ("AB Acme", "Acme AS"), ("AS Acme", "AB Acme"),
    ("Acme Group AB", "AS Acme Group"),
])
def test_a_company_form_can_stand_before_the_name(either_pipeline, known, other):
    _teach(either_pipeline, PRICE.format(known, "€80"), "actually it's €85")

    for value in "€85", "€70":
        assert either_pipeline().check_egress(
            PRICE.format(other, value)).decision == GroundingDecision.ESCALATE
    form, *name = known.split()
    turned = " ".join([*name, form])
    assert either_pipeline().check_egress(
        PRICE.format(turned, "€70")).decision == GroundingDecision.BLOCK


def test_as_before_a_name_is_mostly_a_word(either_pipeline):
    _teach(either_pipeline, PRICE.format("Acme AB", "€80"), "actually it's €85")

    for said in "As Acme", "Fell again, as Acme", "While limited Acme":
        assert either_pipeline().check_egress(
            PRICE.format(said, "€70")).decision in HELD_BACK


def test_what_the_answer_says_of_another_company_does_not_count(beliefs, pipeline):
    """At least once the user has written the whole sentence again."""
    other = "Nordea share price was €9 adjusted for the split on April 14, 2022."
    for value, said in ("€0.60", f"{SAID} {other}"), ("€0.61", f"{other} {SAID}"):
        _teach_again(pipeline, said, f"No, Tallink share price was {value} on April 14, 2022.")
        assert _values(beliefs) == [value]
    porsche = "{} {} adjusted for the split.".format(
        PRICE.format("Porsche AG", "€80"), PRICE.format("Porsche SE", "€60").rstrip("."))
    _teach_again(pipeline, porsche, "No, the Porsche AG share price was €85 on April 14, 2022.")
    assert "NOT SAVED" in _teach(
        pipeline, porsche, "No, the Porsche SE share price was €65 on April 14, 2022.")[0]
    _teach_again(pipeline, "Porsche AG net profit was €10 million in Q3 2024, adjusted for one-offs.",
                 "No, Porsche AG revenue was €65 million in Q3 2024.")
    assert "NOT SAVED" in _teach(
        pipeline, "Porsche AG net profit was €10 million in Q3 2024, adjusted for one-offs.",
        "No, Porsche AG profit was €65 million in Q3 2024.")[0]
    assert sorted(_values(beliefs)) == ["€0.61", "€65 million", "€85"]

    profits = ("Tallink net profit was €10 million in Q3 2024."
               " Nordea net profit was €0.20 per share in Q3 2024.")
    assert "NOT SAVED" not in _teach(
        pipeline, profits,
        "No, Tallink net profit was €12 million in Q3 2024.")[0]


@pytest.mark.parametrize("what_else", [
    "while volume was adjusted for seasonality", "with volume adjusted for the season",
    "but the volume was adjusted", "volume was adjusted for seasonality",
    "after volume was adjusted for seasonality", "once ticket sales were adjusted",
    "while volume rose and was adjusted for the season", "while interest rates were adjusted",
])
def test_an_undated_price_is_checked_whatever_is_said_after_it(either_pipeline, what_else):
    said = "Tallink share price is {}."
    _teach(either_pipeline, said.format("€0.65"), "actually it's €0.595")

    assert either_pipeline().check_egress(
        said.format(f"€0.65, {what_else}")).decision in HELD_BACK


@pytest.mark.parametrize("what_else", [
    "adjusted for the split", "while shares in Nordea were adjusted", "on average",
])
def test_an_undated_price_that_may_be_another_figure_is_asked_about(either_pipeline, what_else):
    said = "Tallink share price is {}."
    _teach(either_pipeline, said.format("€0.65"), "actually it's €0.595")

    asked = either_pipeline().check_egress(said.format(f"€0.65, {what_else}"))
    assert asked.decision == GroundingDecision.ESCALATE
    assert "I can't tell for certain which figure that is" in asked.text
    assert not either_pipeline().check_egress(
        said.format(f"€0.595, {what_else}")).transformed


@pytest.mark.parametrize("known", [("AG",), ("SE",), ("AG", "SE")])
def test_a_company_can_be_known_from_another_figure(either_pipeline, known):
    _teach(either_pipeline, PRICE.format("Porsche AG", "€80"), "actually it's €85")
    for form in known:
        _teach(either_pipeline, f"Porsche {form} net profit was €10 million in Q3 2024.",
               "actually it was €12 million")

    saved = "NOT SAVED" not in _teach(
        either_pipeline, PRICE.format("Porsche", "€85"), "actually it's €90")[0]

    assert saved == (known == ("AG",))
    assert either_pipeline().check_egress(PRICE.format("Porsche AG", "€85")).decision == (
        GroundingDecision.BLOCK if saved else GroundingDecision.ALLOW)


def test_a_price_keeps_the_company_known_from_another_figure(either_pipeline):
    profit = "Porsche {} net profit was €10 million in Q3 2024."
    _teach(either_pipeline, profit.format("AG"), "actually it was €12 million")
    _teach(either_pipeline, PRICE.format("Porsche", "€80"), "actually it's €85")
    _teach(either_pipeline, profit.format("SE"), "actually it was €14 million")

    assert either_pipeline().check_egress(
        PRICE.format("Porsche AG", "€85")).decision == GroundingDecision.ALLOW
    assert either_pipeline().check_egress(
        PRICE.format("Porsche SE", "€85")).decision == GroundingDecision.ESCALATE


def test_only_what_is_known_of_the_company_itself_counts(either_pipeline):
    """In a search, "_" and "%" stand for any letters."""
    beliefs = either_pipeline().beliefs
    for whose in "a_b", "axb", "a%b", "b", "a!b", "A_B", "x@a_b":
        beliefs.upsert(f"share_price@{whose}::2022-04-14", "€85", [], confidence=0.9)

    for whose in "a_b", "a%b", "a!b":
        assert [belief.about for belief in beliefs.find_all_of(whose)] == [f"share_price@{whose}"]


@pytest.mark.parametrize("saved, said", [
    ("acme_bv::2022-04-14", "Acme BV"), ("acme_bv::2022-04-14", "Acme"),
    ("acme_kg::2022-04-14", "Acme GmbH & Co. KG"), ("acme_foods_llp::2022-04-14", "Acme Foods LLP"),
    ("acme_bv::2022-04-14::group", "Acme Group BV"), ("bv_acme::2022-04-14", "BV Acme"),
    ("kg_acme_foods::2022-04-14", "Acme Foods KG"), ("acme_bv_foods::2022-04-14", "Acme Foods"),
])
def test_a_price_saved_with_the_form_in_the_name_is_found(either_pipeline, saved, said):
    beliefs = either_pipeline().beliefs
    beliefs.upsert(f"share_price@{saved}", "85 EUR", [{"source": "user_correction"}], confidence=0.9)
    wrong = PRICE.format(said, "€80")

    assert either_pipeline().check_egress(wrong).decision == GroundingDecision.BLOCK
    assert either_pipeline().check_egress(
        PRICE.format("Acme SE", "€80")).decision == GroundingDecision.ESCALATE
    _teach(either_pipeline, wrong, "actually it's €86")

    assert [belief.value for belief in beliefs.find_all_of(
        "acme_foods" if "foods" in saved else "acme")] == ["€86"]


@pytest.mark.parametrize("note, clear", [
    ("Gross profit grew rapidly.", True), ("The adjusted profit was higher.", True),
    ("The adjusted net profit grew rapidly.", False), ("This is the gross profit.", False),
    ("The gross profit is shown.", False), ("This gross profit is high.", False),
])
def test_a_net_profit_is_not_the_gross_one_of_another_sentence(either_pipeline, note, clear):
    said = "Tallink net profit was €10 million in Q3 2024. "
    assert clear or "NOT SAVED" in _teach(either_pipeline, said + note, "actually it was €12 million")[0]
    _teach(either_pipeline, said, "actually it was €12 million")

    assert either_pipeline().check_egress(said + note).decision in (
        HELD_BACK if clear else [GroundingDecision.ESCALATE])


def test_a_company_form_in_small_letters_is_no_other_company(either_pipeline):
    _teach(either_pipeline, PRICE.format("Porsche AG", "€80"), "actually it's €85")
    _teach(either_pipeline, PRICE.format("Porsche se", "€60"), "actually it was €65")

    assert either_pipeline().check_egress(
        PRICE.format("Porsche AG", "€85")).decision == GroundingDecision.ALLOW
    assert either_pipeline().check_egress(
        PRICE.format("Porsche SE", "€65")).decision != GroundingDecision.BLOCK


@pytest.mark.parametrize("said", [
    "The share price of Acme {} was €85 on April 14, 2022.",
    "The share price was €85 on April 14, 2022 for Acme {}.",
    "At Acme {} the share price was €85 on April 14, 2022.",
])
def test_a_company_form_counts_wherever_it_stands(either_pipeline, said):
    _teach(either_pipeline, PRICE.format("Acme Corp", "€80"), "actually it's €85")

    for form in "Limited", "limited", "holdings", "se":
        assert either_pipeline().check_egress(
            said.format(form)).decision == GroundingDecision.ESCALATE
    assert either_pipeline().check_egress(said.format("corp")).decision in (
        GroundingDecision.ALLOW, GroundingDecision.ESCALATE)
    assert either_pipeline().check_egress(
        "Acme limited its losses. Acme share price was €70 on April 14, 2022."
    ).decision in HELD_BACK


@pytest.mark.parametrize("again", ["on average", "(average)", "on a daily average basis"])
def test_a_kind_of_figure_said_twice_is_that_kind(either_pipeline, again):
    said = "Tallink average share price was {}{}."
    _teach(either_pipeline, said.format("€0.65", " today"), "actually it's €0.595")

    for when in "", " on April 14, 2022":
        _teach(either_pipeline, said.format("€0.65", when), "actually it's €0.595")
        assert either_pipeline().check_egress(
            said.format("€0.65", f" {again}{when}")).decision in HELD_BACK


def test_a_belief_stored_under_a_fuller_name_replaces_the_older_one(beliefs, pipeline):
    _teach(pipeline, PRICE.format("Tallink", "€0.65"), "actually it's €0.60")
    _teach(pipeline, PRICE.format("Tallink Grupp", "€0.60"), "actually it's €0.595")

    (old, status, replaced_by), = beliefs.execute(
        "SELECT belief_id, belief_status, superseded_by FROM beliefs"
        " WHERE belief_status != 'ACTIVE'").fetchall()
    (new,), = beliefs.execute(
        "SELECT belief_id FROM beliefs WHERE belief_status = 'ACTIVE'").fetchall()
    assert status == "SUPERSEDED" and replaced_by == new != old


def test_the_user_can_say_which_company_of_that_name_was_meant(either_pipeline):
    _teach(either_pipeline, PRICE.format("Porsche", "€80"), "actually it's €85")
    said = PRICE.format("Porsche", "€85")

    assert "NOT SAVED" not in _teach(
        either_pipeline, said, "No, the Porsche AG share price was €85 on April 14, 2022.")[0]

    assert either_pipeline().check_egress(
        PRICE.format("Porsche SE", "€60")).decision == GroundingDecision.ESCALATE
    assert either_pipeline().check_egress(
        PRICE.format("Porsche AG", "€85")).decision == GroundingDecision.ALLOW


def test_the_company_can_be_known_from_another_day(either_pipeline):
    for company, value in ("Porsche AG", "€85"), ("Porsche SE", "€65"):
        _teach(either_pipeline, PRICE.format(company, "€80"), f"actually it's {value}")
    may = "{} share price was {} on May 2, 2022."
    _teach(either_pipeline, may.format("Porsche AG", "€80"), "actually it's €90")

    assert either_pipeline().check_egress(
        may.format("Porsche", "€70")).decision == GroundingDecision.ESCALATE
    assert "NOT SAVED" in _teach(
        either_pipeline, may.format("Porsche", "€70"), "actually it's €71")[0]


@pytest.mark.parametrize("fails", ["INSERT", "SET belief_status", "COMMIT"])
def test_a_correction_is_saved_as_a_whole_or_not_at_all(beliefs, pipeline, monkeypatch, fails):
    _teach(pipeline, SAID, CORRECTION)
    run = db.execute_required

    def broken(query: str, *rest: Any) -> list:
        if fails in query:
            raise RuntimeError("no connection")
        return run(query, *rest)

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute_required", broken)
        if fails == "COMMIT":
            patch.setattr(db, "transaction", _broken_at_the_end(db.transaction))
        assert "NOT SAVED" in _teach(pipeline, SAID, "actually it's €0.61")[0]

    assert _values(beliefs) == ["€0.595"]


def _broken_at_the_end(transaction: Callable) -> Callable:
    @contextmanager
    def broken() -> Iterator[None]:
        with transaction():
            yield
            raise RuntimeError("no connection")
    return broken


def test_a_correction_first_waits_for_those_of_the_same_company(beliefs, pipeline):
    """Also for those on another server: the database keeps the lock."""
    for company in "Porsche AG", "Porsche SE", "Tallink":
        beliefs.asked.clear()
        _teach(pipeline, PRICE.format(company, "€80"), "actually it's €85")
        in_one = beliefs.asked[beliefs.asked.index("BEGIN"):beliefs.asked.index("COMMIT")]
        assert ["lock" in query for query in in_one[1:]][:3] == [True, True, False]
        assert "INSERT" in in_one[-1]

    porsche, porsche_too, tallink = beliefs.locks
    assert porsche == porsche_too != tallink


class _DatabaseError(Exception):
    """An error that psycopg2 raises."""


class _ConnectionLost(_DatabaseError):
    """The same, about the connection."""


class _Connection:
    """Notes what a connection to PostgreSQL is asked to do."""
    closed = 0

    def __init__(self) -> None:
        self.autocommit = True
        self.asked: list[str] = []

    def cursor(self) -> _Connection:
        return self

    __enter__ = cursor

    def __exit__(self, *_error: Any) -> None:
        pass

    def execute(self, query: str, _params: tuple = ()) -> None:
        self.asked.append(query + (" alone" if self.autocommit else ""))
        if query == "wrong":
            raise _DatabaseError("wrong")

    def commit(self) -> None:
        self.asked.append("commit")

    def rollback(self) -> None:
        raise AssertionError("waits for an answer that may never come")


@pytest.fixture
def connections(monkeypatch) -> tuple[list[_Connection], list[_Connection]]:
    """Those of the pool, and those that were given back to it."""
    made: list = []
    back: list = []

    class Pool:
        def getconn(self) -> _Connection:
            made.append(_Connection())
            return made[-1]

        def putconn(self, connection: _Connection, close: bool = False) -> None:
            connection.closed = connection.closed or int(close)
            back.append(connection)

    monkeypatch.setattr(db, "get_pool", Pool)
    monkeypatch.setattr(db, "psycopg2", SimpleNamespace(
        Error=_DatabaseError, InternalError=_DatabaseError,
        InterfaceError=_ConnectionLost, OperationalError=_ConnectionLost))
    monkeypatch.setattr(db, "pg_pool", SimpleNamespace(PoolError=_ConnectionLost))
    return made, back


def test_a_transaction_keeps_its_queries_together(connections):
    made, back = connections
    with db.transaction():
        db.execute_required("one")
        with db.transaction():
            db.execute_required("two")
    db.execute_required("three")

    assert [connection.asked for connection in made] == [
        ["one", "two", "commit"], ["three alone"]]
    assert back == made


def test_what_follows_a_transaction_waits_for_the_outermost(connections, caplog):
    made, _ = connections

    def follow(number: int) -> None:
        db.execute_required(f"follow {number}")
        if number == 1:
            raise ValueError("the copy is not there")

    with db.transaction():
        with db.transaction():
            db.execute_required("one")
            db.after_commit(lambda: follow(1))
        db.after_commit(lambda: follow(2))
        db.execute_required("two")
    db.after_commit(lambda: follow(3))

    assert [connection.asked for connection in made] == [
        ["one", "two", "commit"], ["follow 1 alone"], ["follow 2 alone"], ["follow 3 alone"]]
    assert "what follows a transaction failed" in caplog.text


@pytest.mark.parametrize("fails", ["the block", "a query", "a swallowed query", "commit"])
def test_nothing_follows_a_transaction_that_is_taken_back(connections, monkeypatch, fails):
    done: list = []
    if fails == "commit":
        monkeypatch.setattr(_Connection, "commit", lambda self: self.execute("wrong"))
    with pytest.raises((_DatabaseError, ValueError)):
        with db.transaction():
            with db.transaction():
                db.after_commit(lambda: done.append(1))
            if fails == "the block":
                raise ValueError("something else")
            if "query" in fails:
                (db.execute if "swallowed" in fails else db.execute_required)("wrong")
    db.after_commit(lambda: done.append(2))

    assert done == [2]


@pytest.mark.parametrize("stored", [True, False])
def test_only_what_is_stored_in_the_end_is_copied(beliefs, pipeline, monkeypatch, stored):
    """The correction can be part of a transaction that is taken back later."""
    _teach(pipeline, SAID, CORRECTION)
    old = beliefs.execute("SELECT belief_id FROM beliefs").fetchone()["belief_id"]
    copied: list = []
    monkeypatch.setattr(
        BeliefStore, "_mirror", staticmethod(lambda belief: copied.append(belief.belief_id)))
    monkeypatch.setattr(
        BeliefStore, "_mirror_replaced", staticmethod(lambda *ids: copied.append(ids)))
    new: list = []

    with suppress(ValueError), db.transaction():
        def choose(facts: list) -> tuple[str, list[str]]:
            return "price", [old]

        assert BeliefStore().replace_facts("Tallink", choose, "€0.61", [], 0.9) == 1
        new += [row["belief_id"] for row in beliefs.execute(
            "SELECT belief_id FROM beliefs WHERE belief_id != ?", (old,))]
        assert not copied
        if not stored:
            raise ValueError("something else failed")

    assert copied == ([new[0], ([old], new[0])] if stored else [])


@pytest.mark.parametrize("swallowed", [True, False])
def test_a_transaction_with_a_failed_query_changes_nothing(connections, swallowed):
    made, back = connections
    with pytest.raises(_DatabaseError):
        with db.transaction():
            db.execute_required("one")
            (db.execute if swallowed else db.execute_required)("wrong")
    db.execute_required("three")

    assert [connection.asked for connection in made] == [
        ["one", "wrong"], ["three alone"]]
    assert back == made and [connection.closed for connection in made] == [1, 0]


def test_what_a_correction_replaces_is_dated_after_the_wait(beliefs, pipeline):
    """What reads the beliefs that changed since its last run must not miss it."""
    _teach(pipeline, SAID, "actually it's €0.60")
    _teach(pipeline, SAID, "actually it's €0.61")

    assert [row["last_updated"] for row in beliefs.execute(
        "SELECT last_updated FROM beliefs WHERE belief_status = 'SUPERSEDED'")] == ["now"]


def test_an_error_that_postgresql_does_not_know_of_counts_too(connections, monkeypatch):
    def unsent(_self: _Connection, query: str, _params: tuple = ()) -> None:
        if query == "wrong":
            raise _DatabaseError("can't adapt type")

    monkeypatch.setattr(_Connection, "execute", unsent)
    made, _ = connections
    with pytest.raises(_DatabaseError):
        with db.transaction():
            db.execute_required("one")
            db.execute("wrong")
    with pytest.raises(_DatabaseError):
        with db.transaction():
            with suppress(ValueError), db.transaction():
                db.execute_required("one")
                raise ValueError("only half of it is done")

    assert [(connection.asked, connection.closed) for connection in made] == [([], 1)] * 2


def test_a_connection_that_cannot_be_used_restarts_the_pool(connections, monkeypatch):
    restarts: list = []
    monkeypatch.setattr(db, "_reset_pool", lambda: restarts.append(1))
    monkeypatch.setattr(_Connection, "autocommit", property(lambda _: True, _unusable), raising=False)
    with pytest.raises(_ConnectionLost):
        with db.transaction():
            raise AssertionError("not reached")
    assert restarts == [1]


def _unusable(connection: _Connection, _value: bool) -> None:
    if hasattr(connection, "asked"):        # not while it is being made
        raise _ConnectionLost("closed")


@pytest.mark.parametrize("closed", [0, 2])
def test_only_a_lost_connection_restarts_the_pool(connections, monkeypatch, closed):
    """Waiting too long for another correction is an OperationalError as well."""
    made, back = connections
    restarts: list = []
    monkeypatch.setattr(db, "_reset_pool", lambda: restarts.append(1))
    with pytest.raises(_ConnectionLost):
        with db.transaction():
            made[0].closed = closed
            raise _ConnectionLost("no answer")

    assert back == made and bool(restarts) == bool(closed)


@pytest.mark.parametrize("closed", [0, 2])
def test_a_single_query_restarts_the_pool_only_for_a_lost_connection(connections, monkeypatch, closed):
    """Others are perhaps using the pool: it would take back their correction."""
    made, _ = connections
    restarts: list = []
    monkeypatch.setattr(db, "_reset_pool", lambda: restarts.append(1))

    def waits_too_long(conn: object, *_: object) -> list:
        conn.closed = closed
        raise _ConnectionLost("no answer")

    monkeypatch.setattr(db, "_run_query", waits_too_long)
    with pytest.raises(_ConnectionLost):
        db.execute_required("SELECT 1")

    assert len(made) == 1 and bool(restarts) == bool(closed)


@pytest.mark.parametrize("companies", [
    "Porsche AG and Porsche SE", "Porsche SE and Porsche AG", "Porsche AG Porsche SE",
])
def test_two_companies_of_one_name_in_a_sentence_are_two(beliefs, pipeline, companies):
    for company, value in ("Porsche AG", "€85"), ("Porsche SE", "€65"):
        _teach(pipeline, PRICE.format(company, "€80"), f"actually it's {value}")

    for value in "€85", "€65":
        assert pipeline().check_egress(
            PRICE.format(companies, value)).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("gap", [" " * 401, "\t" * 401, " " * 30])
def test_a_gap_does_not_hide_what_figure_it_is(beliefs, pipeline, gap):
    _teach(pipeline, SAID, "actually it's €0.60")

    for said in (f"Adjusted{gap}Tallink share price was €0.60 on April 14, 2022.",
                 f"The share price of{gap}Nordea was €0.60 on April 14, 2022.",
                 f"Nordea{gap}share price was €0.60 on April 14, 2022."):
        assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE
    assert pipeline().check_egress(
        f"Tallink{gap}share price was €0.60 on April 14, 2022.").decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("draft, decision", [
    ("Porsche share price was {} on April 14, 2022. Porsche SE is a holding company.",
     GroundingDecision.ESCALATE),
    ("Porsche share price was {} on April 14, 2022. Porsche AG makes cars.",
     GroundingDecision.ESCALATE),
    ("Porsche share price was {} on April 14, 2022.", GroundingDecision.BLOCK),
    ("It was {} on April 14, 2022.", GroundingDecision.BLOCK),
])
def test_which_company_of_that_name_can_be_said_in_the_question(
        beliefs, pipeline, draft, decision):
    for company, value in ("Porsche AG", "€85"), ("Porsche SE", "€65"):
        _teach(pipeline, PRICE.format(company, "€80"), f"actually it's {value}")

    assert pipeline().check_egress(
        draft.format("€65"), user_message="What was the Porsche AG share price on April 14, 2022?",
    ).decision == decision


def test_a_correction_with_group_replaces_the_one_without(either_pipeline):
    for company, value in ("Tallink", "€0.61"), ("Tallink Grupp AS", "€0.62"), (
            "Tallink", "€0.595"):
        assert "NOT SAVED" not in _teach(
            either_pipeline, PRICE.format(company, "€0.65"), f"actually it's {value}")[0]
        for name in "Tallink", "Tallink Grupp", "Tallink Grupp AS":
            assert value in either_pipeline().check_egress(PRICE.format(name, "€0.65")).text


def test_what_was_stored_without_the_full_name_is_retired(beliefs, pipeline):
    for company, value in ("Tallink", "€0.61"), ("Tallink Grupp", "€0.62"), (
            "Tallink Grupp AS", "€0.595"):
        _teach(pipeline, PRICE.format(company, "€0.65"), f"actually it's {value}")

    assert _values(beliefs) == ["€0.595"]


def test_an_answer_with_two_companies_of_one_name_does_not_say_which(beliefs, pipeline):
    said = (PRICE.format("SoftBank Corp.", "€12") + " "
            + PRICE.format("SoftBank Group Corp.", "€40"))

    assert "NOT SAVED" in _teach(pipeline, said, "actually it's €41")[0]
    assert "NOT SAVED" not in _teach(
        pipeline, said, "No, the SoftBank Group Corp. share price was €41 on April 14, 2022.")[0]

    checked = pipeline().check_egress(said)
    assert "€41" in checked.text and "€12" not in checked.text


@pytest.mark.parametrize("said, first, then", [
    (SAID, "€0.595", "€0.61"),
    ("Tallink Grupp AS average share price was €0.65 on April 14, 2022.", "€0.595", "€0.61"),
    ("SoftBank Group Corp. share price was €40 on April 14, 2022.", "€41", "€42"),
    ("Porsche AG share price was €80 on April 14, 2022.", "€85", "€86"),
    ("The share price of Bank of China was €0.40 on April 14, 2022.", "€0.45", "€0.46"),
    ("Tallink's net profit was €10 million in Q3 2024.", "€12 million", "€13 million"),
    ("Tallinna Sadam operating profit was €10 million in Q3 2024.", "€12 million", "€13 million"),
    ("Tallink profit was €0.20 per share in Q3 2024.", "€0.25", "€0.26"),
])
def test_a_correction_can_follow_the_answer_that_was_held_back(
        beliefs, pipeline, said, first, then):
    """That answer has to say which figure it is about."""
    _teach(pipeline, said, f"actually it's {first}")
    held_back = pipeline().check_egress(said)
    assert held_back.decision == GroundingDecision.BLOCK

    assert "NOT SAVED" not in _teach(pipeline, held_back.text, f"no, it was {then}")[0]

    assert _values(beliefs) == [then]
    assert then in pipeline().check_egress(said).text


@pytest.mark.parametrize("draft, is_plain", [
    ("It was {} on April 14, 2022.", True),
    ("Tallink was {} on April 14, 2022.", True),
    ("Tallink Grupp closed at {} on April 14, 2022.", True),
    ("On April 14, 2022, it was {}.", True),
    ("Since April 14, 2022 it has been {}.", False),
    ("Shares closed at {} on April 14, 2022.", False),
    ("Here's the price: {} on April 14, 2022.", False),
    ("Hi Mari, it was {} on April 14, 2022.", False),
    ("It was {} on April 14, 2022 (Source: Morningstar).", True),
    ("According to Nasdaq Baltic, it was {} on April 14, 2022.", True),
    ("The price on the Tallinn Stock Exchange was {} on April 14, 2022.", False),
    ("The Tallink share price in Helsinki was {} on April 14, 2022.", False),
    ("The Tallink share price on Thursday, April 14, 2022 was {}.", True),
])
def test_an_answer_need_not_repeat_the_company_of_the_question(beliefs, pipeline, draft, is_plain):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    def decision(value: str) -> GroundingDecision:
        return pipeline().check_egress(
            draft.format(value), user_message=PRICE_QUESTION).decision

    assert decision("€0.595") == (GroundingDecision.ALLOW if is_plain else GroundingDecision.ESCALATE)
    assert decision("€0.65") == (GroundingDecision.BLOCK if is_plain else GroundingDecision.ESCALATE)


def test_a_newer_correction_replaces_the_older_one(beliefs, pipeline):
    pipeline().observe_user_message("actually it's €0.61", prior_response=SAID)
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)

    states = beliefs.execute(
        "SELECT belief_status, count(*) FROM beliefs GROUP BY 1").fetchall()
    assert {row[0]: row[1] for row in states} == {"ACTIVE": 1, "SUPERSEDED": 1}
    assert "0.595" in pipeline().check_egress(SAID).text


def test_a_correction_that_was_not_saved_is_reported(beliefs, pipeline, monkeypatch):
    def down(*_args: Any, **_kwargs: Any) -> list:
        raise RuntimeError("database is down")

    monkeypatch.setattr(db, "execute_required", down)
    audit: list = []

    pipeline(audit).observe_user_message(CORRECTION, prior_response=SAID)

    finding, severity = audit[0]
    assert "NOT SAVED" in finding and severity == "warn"


def test_a_correction_does_not_fade(beliefs, pipeline):
    pipeline().observe_user_message(CORRECTION, prior_response=SAID)
    belief_id, before = beliefs.execute(
        "SELECT belief_id, confidence FROM beliefs").fetchone()

    assert BeliefStore().update_confidence(belief_id, -0.5, "decay", "time") is None

    assert beliefs.execute("SELECT confidence FROM beliefs").fetchone()[0] == before


def _teach(pipeline: Callable, said: str, correction: str) -> list[str]:
    """The user corrects an answer; returns what the audit says about it."""
    audit: list = []
    pipeline(audit).observe_user_message(correction, prior_response=said)
    return [finding for finding, _ in audit]


def _teach_again(pipeline: Callable, said: str, correction: str) -> None:
    """The user is told that a correction was not saved, and writes it again."""
    first = pipeline().observe_user_message(correction, prior_response=said)
    assert first.not_saved
    notice = not_saved_notice(first.normalized_value, first.not_saved)
    assert not pipeline().observe_user_message(correction, prior_response=notice + said).not_saved


def _values(beliefs: sqlite3.Connection) -> list[str]:
    """What is held to be true."""
    return [content.partition(" = ")[2] for (content,) in beliefs.execute(
        "SELECT content FROM beliefs WHERE belief_status = 'ACTIVE'")]


@pytest.mark.parametrize("said, correction, other", [
    # the same first word
    ("Tallinna Sadam share price was €1.20 on April 14, 2022.", "actually it's €1.25",
     "Tallinna Kaubamaja share price was €9.80 on April 14, 2022."),
    ("Deutsche Bank share price was €10.10 on April 14, 2022.", "actually it's €11.20",
     "Deutsche Telekom share price was €17.00 on April 14, 2022."),
    # one name is the end or the beginning of the other
    ("Bank of China share price was €0.40 on April 14, 2022.", "actually it's €0.45",
     "Agricultural Bank of China share price was €0.38 on April 14, 2022."),
    ("The share price of Bank of China was €0.40 on April 14, 2022.", "actually it's €0.45",
     "The share price of Bank of the West was €9.80 on April 14, 2022."),
    # the name of the source is not the name of the company
    ("According to Nasdaq Baltic, Tallink share price was €0.65 on April 14, 2022.",
     CORRECTION,
     "According to Nasdaq Baltic, Harju Elekter share price was €7.10 on April 14, 2022."),
    # another figure of the same company and time
    ("Tallink revenue was €700 million in Q3 2024.", "actually it's €787 million",
     "Tallink net profit was €78 million in Q3 2024."),
    ("Tallink operating profit was €90 million in Q3 2024.", "actually it's €95 million",
     "Tallink net profit was €78 million in Q3 2024."),
    # another currency
    (SAID, CORRECTION, "Tallink share price was SEK 6.10 on April 14, 2022."),
])
def test_a_correction_never_judges_another_figure(
        beliefs, pipeline, said, correction, other):
    assert "NOT SAVED" not in _teach(pipeline, said, correction)[0]
    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK

    result = pipeline().check_egress(other)

    assert result.decision == GroundingDecision.ESCALATE


def test_what_is_said_without_a_day_is_about_today(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    today = pipeline().check_egress(
        "Tallink share price is €0.71 (Source: Nasdaq Baltic).",
        user_message="what is the tallink share price")

    assert today.decision != GroundingDecision.BLOCK
    assert "0.595" not in today.text


TODAY = "Tallink share price is €0.65 (Source: Nasdaq Baltic)."


@pytest.mark.parametrize("later", [
    "will be €0.71 tomorrow",
    "will be €0.71",
    "is expected to be €0.71 on Monday",
    "could be €0.71 in two weeks",
    "is seen at €0.71 at the end of the year",
])
def test_a_forecast_is_not_about_today(beliefs, pipeline, later):
    _teach(pipeline, TODAY, CORRECTION)
    assert pipeline().check_egress(TODAY).decision == GroundingDecision.BLOCK

    result = pipeline().check_egress(TODAY.replace("is €0.65", later))

    assert result.decision != GroundingDecision.BLOCK
    assert "0.595" not in result.text


def test_a_current_figure_without_source_or_date_is_held_against_a_correction(
        beliefs, pipeline):
    said = "Tallink share price is €0.65."
    _teach(pipeline, said, CORRECTION)

    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK
    # What the user has said nothing about needs no backing.
    assert pipeline().check_egress("Nordea share price is €9.10.").skipped


@pytest.mark.parametrize("said", [
    "Tallink share price is not €0.65.",
    "Tallink share price isn't €0.65.",
    "Tallink share price is no longer €0.65.",
    "Tallink share price was never at €0.65.",
    "Tallink share price is not the €0.65 I gave.",
    "The Tallink share price of €0.65 I gave was wrong.",
    "€0.65 is not correct as the Tallink share price.",
])
def test_a_value_that_is_called_wrong_is_not_claimed(beliefs, pipeline, said):
    _teach(pipeline, "Tallink share price is €0.65.", CORRECTION)

    assert pipeline().check_egress(said).text == said


@pytest.mark.parametrize("said", [
    "Tallink share price is not only up, it is €0.65.",
    "Tallink share price is €0.65 and the old one was wrong.",
])
def test_a_value_beside_something_wrong_is_not_confirmed(beliefs, pipeline, said):
    _teach(pipeline, "Tallink share price is €0.65.", CORRECTION)

    result = pipeline().check_egress(said)
    assert result.skipped or result.decision in HELD_BACK
    dated = pipeline().check_egress(said.rstrip(".") + " on April 14, 2022.")
    assert dated.decision in HELD_BACK


def test_an_answer_that_promises_something_is_still_about_today(beliefs, pipeline):
    _teach(pipeline, TODAY, CORRECTION)

    result = pipeline().check_egress(f"{TODAY} I will keep an eye on it.")

    assert result.decision in HELD_BACK


def test_a_weekday_beside_a_date_is_part_of_it(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    said = SAID.replace("April 14", "Thursday, April 14")

    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK


def test_each_amount_is_judged_for_its_own_company(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    both = pipeline().check_egress(
        "On April 14, 2022 Tallink share price was €0.595 and "
        "Nordea share price was €9.10.")

    assert both.decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("day", ["14 April 2022", "14.04.2022", "2022-04-14"])
def test_a_day_is_the_same_day_however_it_is_written(beliefs, pipeline, day):
    _teach(pipeline, f"Tallink share price was €0.65 on {day}.", CORRECTION)

    assert pipeline().check_egress(SAID).decision == GroundingDecision.BLOCK
    assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("one, other, same", [
    ("€1 000 million", "€0 million", False),
    ("1 000 million", "0 million", False),
    ("€14 250", "€250", False),
    ("€14 250", "€14,250", True),
    ("1 250 million", "€1.25 billion", True),
    # "on April 14 250 million EUR": the 14 can be the end of a day
    ("14 250 million EUR", "250 million EUR", None),
    ("14 250 000 EUR", "250 000 EUR", None),
    ("€5", "$5", None),
    # In English a comma groups thousands and a point does not. Not everywhere.
    ("€1,250", "€1250", True),
    ("€1.250", "€1.25", True),
    ("€1.250", "€1250", None),
    ("€1.250", "€1,250", None),
    ("€1,250", "€1.25", None),
])
def test_an_unclear_amount_neither_confirms_nor_contradicts(one, other, same):
    assert same_amount(one, other) is same
    assert same_amount(other, one) is same


def test_a_billion_does_not_confirm_zero(beliefs, pipeline):
    said = "Tallink revenue was €700 million in Q3 2024."
    _teach(pipeline, said, "actually it's €1 000 million")

    for wrong in ("€0 million", "€0"):
        result = pipeline().check_egress(said.replace("€700 million", wrong))
        assert result.decision == GroundingDecision.BLOCK


@pytest.mark.parametrize("corrected, repeated", [
    ("€0,595", "€0.595"),
    ("€1250", "€1,250"),
    ("€1234.50", "€1,234.50"),
    ("€787 million", "€787,000,000"),
    ("€787 m", "€787 million"),
    ("787 M EUR", "€787 million"),
    ("EUR 1.2 bn", "€1200 million"),
    ("€1.2 mrd", "€1200 million"),
])
def test_an_amount_is_the_same_however_it_is_written(
        beliefs, pipeline, corrected, repeated):
    is_large = "m" in repeated or "," in repeated and len(repeated) > 9
    said = ("Tallink revenue was €5 million in Q3 2024." if is_large
            else "Tallink share price was €5 on April 14, 2022.")
    _teach(pipeline, said, f"actually it's {corrected}")

    again = pipeline().check_egress(re.sub("€5( million)?", repeated, said))

    assert again.decision == GroundingDecision.ALLOW
    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK


@pytest.mark.parametrize("message", [
    "I have no more than €500 to invest",
    "actually not €0.65",
    "Actually NOT €0.65",
    "no, it is €0.10 cheaper elsewhere",
    "actually it was up €0.02",
    "actually it was between €0.50 and €0.70",
    "actually it's about €0.60",
    "actually it was €0.595 or €0.71",
    "actually it was €0.595, or maybe €0.71",
    "actually it was €0.595/€0.71",
    "actually it was €0.595 and €0.71",
    "actually it was EUR 0.595 and EUR 0.71",
    "actually it was 0.595 EUR and 0.71 EUR",
    "actually it was €0.595 to EUR 0.71",
    "actually it was €0.595, €0.71",
    "actually it was €0.595 at first and €0.71 later",
    "actually it was €0.595. Or maybe it was €0.71.",
    "actually it was €0.595?",
])
def test_not_every_amount_is_a_correction(beliefs, pipeline, message):
    _teach(pipeline, SAID, message)

    assert _values(beliefs) == []


@pytest.mark.parametrize("said, message", [
    # whose price?
    ("The share price was €0.65 on April 14, 2022.", CORRECTION),
    # which of the two?
    ("Tallink share price was €0.65 on April 14, 2022. "
     "Nordea share price was €9.10 on April 14, 2022.", CORRECTION),
    # of which day?
    ("Tallink share price was €0.65 last spring.", CORRECTION),
    # of a company the answer was not about
    (SAID, "actually, Tallinna Vesi was €14.20"),
    (SAID, "Tallinna Vesi: no, it was €14.20"),
    (SAID, "Nordea was actually €9.20"),
    (SAID, "Nordea Bank, no, €9.20"),
    (SAID, "actually it was €14.20 for nordea"),
])
def test_an_unclear_correction_is_not_saved_and_that_is_reported(
        beliefs, pipeline, said, message):
    findings = _teach(pipeline, said, message)

    assert "NOT SAVED" in findings[0] and "not clear" in findings[0]
    assert _values(beliefs) == []


def test_the_user_may_correct_with_another_day_or_company(beliefs, pipeline):
    _teach(pipeline, SAID, "actually it was €0.61 on May 2, 2022")

    assert pipeline().check_egress(SAID).decision == GroundingDecision.ESCALATE
    assert pipeline().check_egress(
        "Tallink share price was €0.61 on May 2, 2022."
    ).decision == GroundingDecision.ALLOW


def test_of_two_corrections_at_the_same_time_one_stays(beliefs):
    """Each retires the other's fact, unless only older ones are retired."""
    store = BeliefStore()
    first, second = Phase2BeliefAdapter(store), Phase2BeliefAdapter(store)
    key, evidence = "share_price@tallink::2022-04-14", [{"source": "user_correction"}]

    one = first.upsert(key, "€0.61", evidence, confidence=0.9)
    two = second.upsert(key, "€0.595", evidence, confidence=0.9)
    second.supersede_others(key, two.belief_id, reason="user_correction")
    first.supersede_others(key, one.belief_id, reason="user_correction")

    assert _values(beliefs) == ["€0.595"]


def test_a_correction_that_is_stored_late_does_not_come_back(beliefs):
    """The first one waits for the model while the second is stored."""
    adapter = Phase2BeliefAdapter(BeliefStore())
    key, evidence = "share_price@tallink::2022-04-14", [{"source": "user_correction"}]

    late = adapter.upsert(key, "€0.61", evidence, confidence=0.9)
    beliefs.execute("UPDATE beliefs SET belief_status = 'not stored yet'")
    newer = adapter.upsert(key, "€0.595", evidence, confidence=0.9)
    adapter.supersede_others(key, newer.belief_id, reason="user_correction")
    beliefs.execute("UPDATE beliefs SET belief_status = 'ACTIVE' WHERE belief_id = ?",
                    (late.belief_id,))
    adapter.supersede_others(key, late.belief_id, reason="user_correction")

    assert _values(beliefs) == ["€0.595"]
    assert beliefs.execute("SELECT superseded_by FROM beliefs WHERE belief_id = ?",
                           (late.belief_id,)).fetchone()[0] == newer.belief_id


@pytest.mark.parametrize("message, is_plain", [
    ("You're wrong about that, it was €0.595", True),
    ("No, €0.595. Use Tallinn Stock Exchange next time.", True),
    ("Actually Tallink was €0.595", True),
    ("actually it's €0.595, not €0.65", True),
    ("actually it's €0.595, not €0.71", True),
    ("actually it was €0.595 instead of EUR 0.65", True),
    ("I think that the price was €0.595 for Tallink", False),
    ("It isn't €0.65, actually it's €0.595", False),
    ("You wrote €0.65. Actually it was €0.595.", False),
    ("actually it was €0.595, that is EUR 0.595", False),
    ("actually it was €0.595, down €0.03", False),
    ("actually it was €0.595 on that day", False),
    ("actually €0.595 was the price", False),
    ("actually €0.595 is correct", False),
    ("actually it was €0.595 according to Nasdaq Baltic", True),
    ("actually it was €0.595, please remember that", False),
    ("actually it was €0.595 (Nasdaq Baltic)", False),
    ("actually it was €0.595, I checked it myself. Can you redo the total?", False),
    ("that is wrong. actually it was €0.595. where did you get €0.65?", False),
    ("you said €0.65 but actually it was €0.595", False),
    ("actually it's €0.595, you may have the wrong day", False),
    ("Actually it was €0.595. You were wrong. Can you redo the total?", False),
    ("Actually it was €0.595. €0.65 is wrong. Please update the report.", False),
    ("Actually it was €0.595. Source: Nasdaq Baltic.", True),
    ("Why €0.65? The correct price is €0.595.", False),
    ("Actually it was €0.595. It was not €0.65.", False),
    ("Actually it was €0.595. That was on April 14, 2022. Thanks for your help.", False),
    ("Good work. You looked at the wrong day. Actually it was €0.595.", False),
    ("actually it was €0.595 and you were wrong", False),
    ("no, €0.595 for Tallink", True),
    ("The correct price is 0.595", True),
    ("I think the price was 0.595", False),
    ("Now, actually it's €0.595", False),
    ("I looked it up now, and it was actually €0.595", False),
    ("No, you mixed up the years, it was €0.595", False),
    ("Wrong, I have the report here: it's €0.595.", False),
])
def test_a_correction_may_be_worded_in_many_ways(beliefs, pipeline, message, is_plain):
    """It is saved, or the user is told that it is not and can write it again."""
    detected = pipeline().observe_user_message(message, prior_response=SAID)

    assert bool(detected.not_saved) != is_plain
    assert _values(beliefs) == [detected.normalized_value] * is_plain
    if not is_plain:
        reply = not_saved_notice(detected.normalized_value, detected.not_saved) + "All right."
        _teach(pipeline, reply, f"Actually, the {CORRECT}")
    assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ALLOW
    assert pipeline().check_egress(SAID).decision == GroundingDecision.BLOCK


@pytest.mark.parametrize("other", [
    "Tallink share price target was €0.90 on April 14, 2022.",
    "Tallink highest share price was €0.70 on April 14, 2022.",
    "Tallink share price fell by €0.03 on April 14, 2022.",
    "Tallink share price was about €0.60 on April 14, 2022.",
])
def test_a_target_a_change_or_an_estimate_is_not_the_price(beliefs, pipeline, other):
    _teach(pipeline, SAID, CORRECTION)

    assert pipeline().check_egress(other).decision == GroundingDecision.ESCALATE


TOTAL = "Tallink profit was €10 million in Q3 2024."


@pytest.mark.parametrize("said, correction", [
    ("Tallink profit per share was €0.30 in Q3 2024.", "actually it was €0.20"),
    ("Tallink profit was €0.30 per share in Q3 2024.", "actually it was €0.20"),
    ("Tallink profit was €0.30 a share in Q3 2024.",
     "actually Tallink profit was €0.20 per share in Q3 2024"),
])
def test_an_amount_per_share_is_not_the_total(beliefs, pipeline, said, correction):
    _teach(pipeline, TOTAL, "actually it was €0.20 per share")
    assert _values(beliefs) == []
    if "a share" in said:
        _teach_again(pipeline, said, correction)
    else:
        assert "NOT SAVED" not in _teach(pipeline, said, correction)[0]

    assert pipeline().check_egress(TOTAL).decision == GroundingDecision.ESCALATE
    for right in ("Tallink profit was €0.20 per share in Q3 2024.",
                  "Tallink profit per share was €0.20 in Q3 2024."):
        assert pipeline().check_egress(right).decision == GroundingDecision.ALLOW
        assert pipeline().check_egress(
            right.replace("0.20", "0.30")).decision == GroundingDecision.BLOCK


@pytest.mark.parametrize("loss", [
    "-€10 million", "€-10 million", "EUR -10 million", "-10 million EUR",
    "−€10 million", "minus €10 million", "negative €10 million",
])
def test_a_loss_is_not_a_profit(beliefs, pipeline, loss):
    said = "Tallink net profit was €10 million in Q3 2024."
    assert "NOT SAVED" not in _teach(pipeline, said, f"actually it was {loss}")[0]

    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK
    for right in (loss, "-€10 million"):
        assert pipeline().check_egress(
            said.replace("€10 million", right)).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("message", [
    "Actually €0.65 is wrong",
    "No, €0.65 was incorrect",
    "actually €0.65 can't be right",
    "actually €0.65, that's wrong",
    "actually €0.65 - that is not right",
    "No. €0.65. Really?",
    "actually €0.65 seems off",
    "actually it was €0.65, as you say",
])
def test_the_value_of_the_answer_is_no_correction_of_it(beliefs, pipeline, message):
    findings = _teach(pipeline, SAID, message)

    assert not findings or "NOT SAVED" in findings[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("message", [
    "actually €0.71 is wrong",
    "actually €0.71 can't be right",
    "actually €0.71, that's wrong",
    "actually €0.71 and that is not correct",
    "actually it was €0.71 below the peak",
    "actually it was €0.71 expected",
    "actually it was €0.71 according to nobody, that is incorrect",
    "the correct price is 5%",
    "the correct price is 0.71 dollars",
    "the correct price is 0.71 percent",
])
def test_what_follows_the_amount_must_be_understood(beliefs, pipeline, message):
    findings = _teach(pipeline, SAID, message)

    assert not findings or "NOT SAVED" in findings[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("message", [
    "actually it was €0.595, not sure",
    "actually it was €0.595, but I'm not certain",
    "actually it was €0.595, I guess",
    "actually it was €0.595. Not sure though.",
    "I'm not sure, but I think the price was €0.595",
    "actually it was €0.595, maybe",
    "actually it was €0.595, probably",
    "actually it was €0.595 if I remember right",
    "actually it was €0.595, if I'm not mistaken",
    "actually it was €0.595, right?",
    "actually it was €0.595, no?",
    "actually it was €0.595 - can you check that",
    "actually it was €0.595, or so I heard",
    "actually it was €0.595, but don't quote me on that",
    "actually, was it €0.595",
    "Apparently it was different: actually it was €0.595",
    "actually it was €0.595, just kidding",
    "no, €0.595, could be",
    "actually it was €0.595, I think",
    "actually it was €0.595, as far as I know",
    "actually it was €0.595, to my knowledge",
    "actually it was €0.595, that's what they say",
    "actually it was €0.595 is what he said",
    "actually it was €0.595, he said",
    "actually it was €0.595, according to a friend",
    "actually it was €0.595, more or less",
    "actually it was €0.595. No, wait.",
    "actually it was €0.595. Scratch that.",
    "actually it was €0.595 in my dream",
    "In my dream it was actually €0.595",
    "actually it was €0.595, for a ticket",
])
def test_a_guess_is_not_saved_as_a_fact(beliefs, pipeline, message):
    findings = _teach(pipeline, SAID, message)

    assert not findings or "NOT SAVED" in findings[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("message", [
    "Actually it was €0.595. That figure is incorrect.",
    "Actually it was €0.595. That is wrong.",
    "Actually it was €0.595. That's not right.",
    "Actually it was €0.595. €0.595 is wrong.",
    "Actually it was €0.595. Disregard that.",
    "Actually it was €0.595. Please ignore my correction.",
    "Actually it was €0.595. My figure is wrong.",
    "Actually it was €0.595. No.",
    "Actually it was €0.595. Right?",
    "Actually it was €0.595. Is that right?",
    "Actually it was €0.595.\nThat is the price of Nordea.",
    "Actually it was €0.595. It is adjusted for the split.",
    "Actually it was €0.595. Is that before the split?",
    "Actually it was €0.595. Change it to 0.61.",
    "This is about Nordea. Actually it was €0.595.",
    "I dreamt this. Actually it was €0.595.",
])
def test_another_sentence_can_take_a_correction_back(beliefs, pipeline, message):
    assert "NOT SAVED" in _teach(pipeline, SAID, message)[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("message", [
    "Actually it was €12 million. That is before tax.",
    "Actually it was €12 million. This excludes one-offs.",
    "Actually it was €12 million. That is for the group.",
    "Actually it was €12 million. That is revenue.",
    "Actually it was €12 million. I mean revenue.",
    "Before tax. Actually it was €12 million.",
])
def test_another_sentence_can_make_it_another_figure(beliefs, pipeline, message):
    said = "Tallink net profit was €10 million in Q3 2024."

    assert "NOT SAVED" in _teach(pipeline, said, message)[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("message", [
    "actually €0.71 is not the price",
    "actually €0.71 is not it",
    "actually €0.71 isn't the share price",
    "actually €0.71 wasn't what it cost",
    "actually €0.71 was never the price",
    "actually €0.71, that's not the price",
    "actually €0.71, that is not it",
    "actually €0.71 has nothing to do with it",
    "actually €0.71 cannot be the price",
])
def test_a_value_that_is_denied_is_not_saved(beliefs, pipeline, message):
    _teach(pipeline, SAID, "actually it was €0.595")
    findings = _teach(pipeline, SAID, message)

    assert not findings or "NOT SAVED" in findings[0]
    assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ALLOW


NINE_MONTHS = "Tallink revenue was €700 million in the nine months ended September 30, 2024."


@pytest.mark.parametrize("when", [
    "in the nine months ended September 30, 2024",
    "on September 30, 2024",
    "in the quarter ended September 30, 2024",
    "in the first nine months of 2024",
    "in 9M 2024",
    "from January to September 2024",
    "in the twelve months to September 2024",
    "since January 2024",
    "by the end of September 2024",
    "year to date in 2024",
    "in the two years to 2024",
    "in 2023/24",
])
def test_a_figure_of_an_unknown_length_of_time_is_not_saved(beliefs, pipeline, when):
    """The revenue of a quarter and of nine months can end on the same day."""
    said = f"Tallink revenue was €700 million {when}."

    assert "NOT SAVED" in _teach(pipeline, said, "actually it was €787 million")[0]
    assert not _values(beliefs)


def test_figures_of_periods_that_end_together_are_not_mixed_up(beliefs, pipeline):
    _teach(pipeline, NINE_MONTHS, "actually it was €787 million")
    _teach(pipeline, NINE_MONTHS.replace("the nine months ended September 30,", "Q3"),
           "actually it was €250 million")

    result = pipeline().check_egress(NINE_MONTHS)
    assert "250" not in result.text
    assert result.decision != GroundingDecision.BLOCK


@pytest.mark.parametrize("when", [
    "in Q3 2024", "in 2024", "in September 2024", "in H1 2024", "for 2024"])
def test_a_figure_of_a_known_length_of_time_is_saved(beliefs, pipeline, when):
    said = f"Tallink revenue was €700 million {when}."

    assert "NOT SAVED" not in _teach(pipeline, said, "actually it was €787 million")[0]
    right = said.replace("700", "787")
    assert pipeline().check_egress(right).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("message", [
    "actually it was €12 million gross",
    "actually it was €12 million (adjusted)",
    "actually it was €12 million, adjusted",
    "actually it was €12 million before tax",
    "actually it was €12 million, excluding one-offs",
    "actually it was €12 million on average",
    "actually it was €12 million, Q2 not Q3",
    "actually it was €12 million in Q2",
])
def test_another_kind_of_figure_does_not_replace_this_one(beliefs, pipeline, message):
    assert "NOT SAVED" in _teach(pipeline, PROFIT, message)[0]


def test_a_correction_without_a_currency_has_that_of_the_answer(beliefs, pipeline):
    assert "NOT SAVED" not in _teach(pipeline, SAID, "The correct price is 0.595")[0]

    other = CORRECT.replace("€", "$")
    assert pipeline().check_egress(other).decision == GroundingDecision.ESCALATE


def test_a_correction_in_an_unknown_currency_is_not_saved(beliefs, pipeline):
    said = SAID.replace("€0.65", "€0.65 ($0.71)")
    findings = _teach(pipeline, said, "The correct price is 0.595")

    assert not findings or "NOT SAVED" in findings[0]
    assert not _values(beliefs)


@pytest.mark.parametrize("bound", [
    ">€787 million", "> €787 million", ">=€787 million", "≥ €787 million",
    "<€787 million", "≤€787 million", "≈€787 million", "±€787 million",
    "€787 million+", "€787 million plus", "€787 million-ish", "€787 million minimum",
    "€787 million max", "€787 million approximately", "€787 million, give or take",
    "€787 million, roughly",
])
def test_a_bound_or_an_estimate_is_not_the_value(beliefs, pipeline, bound):
    said = "Tallink revenue was €700 million in Q3 2024."
    findings = _teach(pipeline, said, f"actually it was {bound}")
    assert not findings or "NOT SAVED" in findings[0]

    assert pipeline().check_egress(
        said.replace("700", "800")).decision == GroundingDecision.ESCALATE
    # Nor does such an answer say what the value is.
    _teach(pipeline, said, "actually it was €790 million")
    assert pipeline().check_egress(
        said.replace("€700 million", bound)).decision == GroundingDecision.ESCALATE


PROFIT = "Tallink net profit was €10 million in Q3 2024."


@pytest.mark.parametrize("said, correction", [
    (PROFIT, "actually it was a €12 million loss"),
    (PROFIT, "actually it was €12 million, but negative"),
    (PROFIT, "actually it was €12 million. That was a loss."),
    (PROFIT, "actually it was €12 million in the red"),
    (PROFIT, "actually it was (€12 million)"),
    # Is that the loss, or a profit after all?
    (PROFIT.replace("€10", "-€10"), "actually it was €12 million"),
    ("Tallink net profit was a €10 million loss in Q3 2024.", "actually it was €12 million"),
])
def test_what_may_be_a_loss_is_not_saved_as_a_profit(beliefs, pipeline, said, correction):
    assert "NOT SAVED" in _teach(pipeline, said, correction)[0]

    assert pipeline().check_egress(
        PROFIT.replace("€10", "€12")).decision == GroundingDecision.ESCALATE


@pytest.mark.parametrize("loss", [
    "Tallink's net profit turned into a €10 million loss in Q3 2024.",
    "Tallink net profit was (€10 million) in Q3 2024.",
    "Tallink net profit was negative at €10 million in Q3 2024.",
])
def test_a_loss_does_not_confirm_a_profit(beliefs, pipeline, loss):
    _teach(pipeline, PROFIT.replace("€10", "€5"), "actually it was €10 million")
    assert pipeline().check_egress(PROFIT).decision == GroundingDecision.ALLOW

    assert pipeline().check_egress(loss).decision == GroundingDecision.ESCALATE


def test_a_loss_beside_another_figure_does_not_matter(beliefs, pipeline):
    revenue = "Tallink revenue was €700 million in Q3 2024."
    price = "Tallink share price (€0.65) on April 14, 2022 followed a loss."
    _teach(pipeline, revenue, "actually it was €787 million, despite the loss")
    _teach(pipeline, SAID, CORRECTION)
    _teach(pipeline, PROFIT, "actually it was €12 million")

    for wrong in (revenue, price, f"{PROFIT} A year before there was a loss."):
        assert pipeline().check_egress(wrong).decision in HELD_BACK


def test_the_correct_figure_can_be_negative(beliefs, pipeline):
    assert "NOT SAVED" not in _teach(
        pipeline, PROFIT, "the correct figure is -€12 million")[0]

    assert pipeline().check_egress(
        PROFIT.replace("€10", "-€12")).decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("now", [
    "actually it is €0.71 today",
    "actually today's price is €0.71",
    "actually it's currently €0.71",
    "actually the current price is €0.71",
    "actually the latest share price is €0.71",
    "actually it's €0.71 right now",
    "actually it is now €0.71",
    "actually it's now €0.71",
    "actually it's €0.71 now.",
    "actually it was €0.71 this morning",
    "actually it is €0.71 at the moment",
])
def test_the_price_of_today_does_not_replace_one_of_the_past(beliefs, pipeline, now):
    _teach(pipeline, SAID, CORRECTION)
    is_plain = now not in ("actually today's price is €0.71", "actually the current price is €0.71")
    assert ("NOT SAVED" not in _teach(pipeline, SAID, now)[0]) == is_plain

    assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ALLOW
    assert pipeline().check_egress(SAID).decision == GroundingDecision.BLOCK
    today = pipeline().check_egress(TODAY)
    assert today.decision == (GroundingDecision.BLOCK if is_plain else GroundingDecision.ESCALATE)
    assert ("0.71" in today.text) == is_plain


def test_a_now_that_may_mean_today_does_not_change_the_past(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    pipeline().observe_user_message("actually now it's €0.71", prior_response=SAID)

    assert pipeline().check_egress(CORRECT).decision == GroundingDecision.ALLOW


def test_an_offer_to_help_today_is_not_the_day_of_the_figure(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    said = f"{SAID} What else can I do for you today?"

    assert pipeline().check_egress(said).decision in HELD_BACK


def test_a_dash_between_words_is_not_a_minus(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)

    for dash in ("-", "–", "—"):
        said = f"Tallink share price on April 14, 2022 {dash} €0.595."
        assert pipeline().check_egress(said).decision in NOT_REFUSED
    assert same_amount("€0.50-€0.70", "€0.50") is True


def test_a_total_after_an_amount_per_share_is_not_saved(beliefs, pipeline):
    said = "Tallink profit was €0.30 per share in Q3 2024."

    for total in ("€10 million", "€10,000,000", "€250,000"):
        assert "NOT SAVED" in _teach(pipeline, said, f"actually it was {total}")[0]
    assert "NOT SAVED" in _teach(
        pipeline, "Tallink profit per share was €0.30 in Q3 2024.",
        "actually the total was €200")[0]
    # As much as before, and yet a total: one of the two is wrong.
    assert "NOT SAVED" in _teach(pipeline, said, "actually total profit was €0.20")[0]


@pytest.mark.parametrize("said, correction", [
    ("Tallink profit was €0.30 per share in Q3 2024.",
     "actually total profit was €10,000,000"),
    ("Tallink profit was €9,000,000 in Q3 2024.", "actually total profit was €10,000,000"),
])
def test_a_total_that_is_called_one_is_no_figure_per_share(beliefs, pipeline, said, correction):
    _teach(pipeline, said, correction)

    assert pipeline().check_egress(TOTAL).decision in NOT_REFUSED
    assert pipeline().check_egress(
        "Tallink profit was €0.20 per share in Q3 2024."
    ).decision == GroundingDecision.ESCALATE


def test_an_amount_that_lost_its_million_is_not_saved(beliefs, pipeline):
    assert "NOT SAVED" in _teach(pipeline, TOTAL, "actually it was €12")[0]


@pytest.mark.parametrize("forecast", [
    "Analysts expected Tallink share price to reach €0.90 on April 14, 2022.",
    "The forecast for the Tallink share price was €0.90 on April 14, 2022.",
    "Tallink share price was expected to be €0.90 on April 14, 2022.",
    "€0.90 was predicted for the Tallink share price on April 14, 2022.",
])
def test_a_forecast_for_a_day_is_not_the_price_of_that_day(beliefs, pipeline, forecast):
    _teach(pipeline, SAID, CORRECTION)

    result = pipeline().check_egress(forecast)

    assert result.decision == GroundingDecision.ESCALATE
    assert _names_only_what_is_verified(result)


def test_a_target_answers_only_a_question_for_one(beliefs, pipeline):
    _teach(pipeline, SAID, CORRECTION)
    draft = "Analysts expected €0.90."

    def decision(question: str) -> GroundingDecision:
        return pipeline().check_egress(draft, user_message=question).decision

    assert decision("What was the Tallink share price on April 14, 2022?") in HELD_BACK
    assert decision("What did analysts expect the Tallink share price to be on "
                    "April 14, 2022?") != GroundingDecision.BLOCK


@pytest.mark.parametrize("said", [
    "As expected, Tallink share price was €0.65 on April 14, 2022.",
    "On April 14, 2022, lower than analysts expected, Tallink share price was €0.65.",
    "Tallink share price was €0.65 on April 14, 2022, which could explain the forecast.",
])
def test_a_price_compared_with_a_forecast_is_still_the_price(beliefs, pipeline, said):
    _teach(pipeline, SAID, CORRECTION)

    assert pipeline().check_egress(said).decision in HELD_BACK
    assert pipeline().check_egress(
        said.replace("0.65", "0.595")).decision in NOT_REFUSED


@pytest.mark.parametrize("status", ["SUPERSEDED", "RETRACTED"])
@pytest.mark.parametrize("change", [0.4, -0.4])
def test_a_replaced_belief_does_not_become_true_again(beliefs, status, change):
    beliefs.execute(
        "INSERT INTO beliefs (belief_id, content, confidence, evidence_sources, "
        "belief_status) VALUES ('b1', 'old', 0.5, '[]', ?)", (status,))

    assert BeliefStore().update_confidence("b1", change, "outcome", "it went well") is None

    assert tuple(beliefs.execute(
        "SELECT belief_status, confidence FROM beliefs").fetchone()) == (status, 0.5)


def test_a_suspended_belief_may_recover(beliefs):
    beliefs.execute(
        "INSERT INTO beliefs (belief_id, content, confidence, evidence_sources, "
        "belief_status) VALUES ('b1', 'old', 0.1, '[]', 'SUSPENDED')")

    assert BeliefStore().update_confidence("b1", 0.9, "outcome", "it went well")

    assert beliefs.execute("SELECT belief_status FROM beliefs").fetchone()[0] == "ACTIVE"


@pytest.mark.parametrize("day", [
    "14 April 2022", "14.04.2022", "14th of April 2022", "Apr 14, 2022", "14/04/2022"])
def test_a_figure_with_a_date_needs_backing_however_it_is_written(beliefs, pipeline, day):
    for text, question in (
        (f"Tallink share price was €0.65 on {day}.", ""),
        ("Tallink share price was €0.65.", f"What was the Tallink share price on {day}?"),
    ):
        result = pipeline().check_egress(text, user_message=question)
        assert result.decision == GroundingDecision.ESCALATE and result.transformed


@pytest.mark.parametrize("amount", [
    "787 million EUR", "EUR 787 million", "€787m", "787,000,000 EUR", "787 000 000 €"])
def test_an_amount_needs_backing_however_it_is_written(beliefs, pipeline, amount):
    said = f"Tallink revenue was {amount} in Q3 2024."
    assert pipeline().check_egress(said).decision == GroundingDecision.ESCALATE

    _teach(pipeline, said, "actually it's 800 million EUR")

    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK
    assert pipeline().check_egress(
        "Tallink revenue was €800 million in Q3 2024.").decision == GroundingDecision.ALLOW


@pytest.mark.parametrize("text, amounts", [
    ("In 2022 €0.60 was paid", ["€0.60"]),
    ("In 2022 EUR 787 million was paid", ["EUR 787 million"]),
    ("On April 14 EUR 0.60 was paid", ["EUR 0.60"]),
    ("0.595 EUR 14.04.2022", ["0.595 EUR"]),
    ("the price is€0.60", ["€0.60"]),
    ("US$5 and HK$6", ["US$5", "HK$6"]),
    ("it took 5 sek", []),
    ("On April 14 €787 m was paid", ["€787 m"]),
    ("787 m EUR, EUR 5 k and $3 B.", ["787 m EUR", "EUR 5 k", "$3 B"]),
    ("5 m of rope for €9 more", ["€9"]),
    ("€5 book", ["€5"]),
    ("€5\nB is next", ["€5"]),
])
def test_an_amount_is_not_mixed_up_with_what_stands_beside_it(text, amounts):
    assert [match[0] for match in amounts_in(text)] == amounts


@pytest.mark.parametrize("when", ["in 2022", "in April 2022", "yesterday"])
def test_without_a_date_only_a_corrected_figure_is_stopped(beliefs, pipeline, when):
    figure = "share price" if when == "yesterday" else "revenue"     # of a day, or of a time
    said = f"Tallink {figure} was €700 million {when}."
    assert pipeline().check_egress(said).skipped

    _teach(pipeline, said, "actually it's €787 million")

    assert pipeline().check_egress(said).decision == GroundingDecision.BLOCK
    assert pipeline().check_egress(said.replace("700", "787")).text == (
        said.replace("700", "787"))
    other = f"Nordea {figure} was €700 million {when}."
    assert pipeline().check_egress(other).skipped


def test_a_long_gap_in_a_text_does_not_hold_up_the_reply(pipeline):
    gap, started = " " * 30_000, time.perf_counter()
    pipeline().observe_user_message(f"{CORRECTION}{gap}x", prior_response=SAID)
    pipeline().check_egress(f"Tallink share price was €0.595{gap}x")
    assert time.perf_counter() - started < 3


@pytest.mark.parametrize("line", [
    "Tallink Grupp share price was €0.65 on April 14, 2022. ", "Tallink share price was €0.65. ",
    "| Tallink Grupp | share price | €0.65 | 2022-04-14 |\n", "with €5 million more it grew ",
])
def test_a_long_answer_with_many_figures_is_checked_fast(beliefs, pipeline, line):
    """A table of 150 prices held the reply back for five seconds."""
    started = time.process_time()

    pipeline().check_egress("On April 14, 2022:\n" + line * 600, user_message=PRICE_QUESTION)

    assert time.process_time() - started < 15
