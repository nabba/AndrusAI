"""The check of figures decides on plain sentences only: one company, one figure,
one amount, at most one day. Anything else is unclear: it is neither confirmed,
nor called wrong, nor saved, and the user is told."""
from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.subia.connections import grounding_chat_bridge as bridge
from app.subia.grounding import pipeline as pipeline_module
from app.subia.grounding.belief_adapter import InMemoryBeliefAdapter
from app.subia.grounding.pipeline import GroundingPipeline, GroundingPipelineConfig
from app.subia.grounding.rewriter import GroundingDecision
from app.subia.grounding.source_registry import SourceRegistry

ALLOW, BLOCK, ASK = GroundingDecision.ALLOW, GroundingDecision.BLOCK, GroundingDecision.ESCALATE
DAY = "April 14, 2022"
SAID = f"Tallink share price was €0.65 on {DAY}."


@pytest.fixture
def pipeline(tmp_path: Path) -> Iterator[GroundingPipeline]:
    """A pipeline without a database, also behind the chat bridge."""
    built = GroundingPipeline(
        belief_adapter=InMemoryBeliefAdapter(),
        source_registry=SourceRegistry(path=tmp_path / "sources.json"),
        narrative_audit_fn=lambda *_what, **_more: None,
        config=GroundingPipelineConfig(enabled=True),
    )
    bridge.reset_pipeline_for_tests(built)
    yield built
    bridge.reset_pipeline_for_tests(None)


def _verified(pipeline: GroundingPipeline) -> dict[str, str]:
    """Every figure that is held to be true, by its key."""
    return {belief.topic_key: belief.value for belief in pipeline.beliefs._by_id.values()
            if belief.status == "ACTIVE"}


# ── Plain sentences are decided ──────────────────────────────────────

PLAIN = [
    "{whose} {what} was {amount} {when}.",
    "{who} {what} was {amount} {when}",
    "The {what} of {who} was {amount} {when}.",
    "{when}, {whose} {what} was {amount}.",
    "According to Nasdaq Baltic, {whose} {what} was {amount} {when}.",
    "{whose} {what} {when} was {amount} (Source: Nasdaq Baltic).",
    "- {who} {what}: {amount} ({day})",
    "**{whose}** {what} was **{amount}** {when}.",
    "Hi! {whose} {what} was {amount} {when}. Let me know if you need anything else.",
]
FIGURES = [
    ("Tallink", "share price", "€0.65", "€0.595", f"on {DAY}", "share_price@tallink::2022-04-14"),
    ("S&P Global", "average share price", "$30", "$31", f"on {DAY}",
     "share_price.average@s_p_global::2022-04-14"),
    ("Tallinna Sadam", "net profit", "€10 million", "€12 million", "in Q3 2024",
     "company_financials.net_profit@tallinna_sadam::2024-q3"),
    ("Porsche AG", "adjusted earnings per share", "€2.10", "€2.30", "in Q4 2023",
     "company_financials.adjusted_earnings_per_share@porsche::2023-q4::ag"),
    ("Merko Ehitus", "EPS", "€0.20", "€0.30", "in Q3 2024", "company_financials.eps@merko_ehitus::2024-q3"),
    ("Acme & Sons Corp.", "operating profit", "€3 million", "€4 million", "in H1 2024",
     "company_financials.operating_profit@acme_sons::2024-h1::corp"),
]


@pytest.mark.parametrize("who, what, wrong, right, when, key", FIGURES)
@pytest.mark.parametrize("form", PLAIN)
def test_a_plain_sentence_is_decided(pipeline, form, who, what, wrong, right, when, key):
    def said(amount: str, who: str = who) -> str:
        words = form.format(who=who, whose=f"{who}'s", what=what, amount=amount, when=when,
                            day=when.split(" ", 1)[1])
        return words[0].upper() + words[1:]

    learned = pipeline.observe_user_message(f"Actually, it was {right}.", prior_response=said(wrong))
    assert not learned.not_saved
    assert _verified(pipeline) == {key: right}

    refused = pipeline.check_egress(said(wrong))
    assert refused.decision == BLOCK and right in refused.text and what.lower() in refused.text
    assert pipeline.check_egress(said(right)).text == said(right)
    other = pipeline.check_egress(said(right, "Nordea"))
    assert other.decision == ASK and right not in other.text


@pytest.mark.parametrize("question", [
    "What was the share price of Tallink on April 14, 2022?", "what was tallink's share price on april 14, 2022",
    "How much was the Tallink share price on 14.04.2022?"])
@pytest.mark.parametrize("answer", ["It was {}.", "It was {} on April 14, 2022.", "Tallink closed at {}.", "{}"])
def test_a_plain_answer_to_a_plain_question_is_decided(pipeline, question, answer):
    pipeline.observe_user_message("Actually, it was €0.595.", prior_response=SAID)

    for value, decision in ("€0.65", BLOCK), ("€0.595", ALLOW):
        assert pipeline.check_egress(answer.format(value), user_message=question).decision == decision


@pytest.mark.parametrize("name", [
    "Bank of China", "S&P Global", "Bank of the Philippine Islands", "Banco de Chile", "Marks & Spencer", "LHV Group",
    "AT&T", "Tallink Grupp AS"])
@pytest.mark.parametrize("question", [
    "What is the share price of {}?", "What's {}'s share price?", "how much is {} share price"])
def test_a_question_can_name_any_company(pipeline, name, question):
    pipeline.observe_user_message(f"Actually, {name}'s share price is €0.45.")

    in_small_letters = question.format(name).lower().replace(" as", " AS")     # "as" is a word, too
    for asked in question.format(name), in_small_letters:
        for value, decision in ("€0.40", BLOCK), ("€0.45", ALLOW):
            assert pipeline.check_egress(f"It is {value}.", user_message=asked).decision == decision


def test_a_price_per_share_is_a_share_price(pipeline):
    pipeline.observe_user_message("Actually, it was €0.595.", prior_response=SAID)
    question = "What was the share price of Tallink on April 14, 2022?"

    for value, decision in ("€0.65", BLOCK), ("€0.595", ALLOW):
        assert pipeline.check_egress(
            f"It was {value} per share.", user_message=question).decision == decision
    assert pipeline.check_egress(
        "It was €0.595 per share.", user_message="What was Tallink's net profit in Q3 2024?").decision == ASK


def test_a_reply_names_the_company_that_the_question_means(pipeline):
    price = "{} share price was {} on April 14, 2022."
    for name, value in ("Porsche AG", "€85"), ("Porsche SE", "€65"):
        pipeline.observe_user_message(
            f"Actually, it was {value}.", prior_response=price.format(name, "€70"))

    refused = pipeline.check_egress(
        price.format("Porsche", "€65"), user_message="What was the Porsche AG share price on April 14, 2022?")
    assert refused.decision == BLOCK and "Porsche AG's share price" in refused.text

    assert not pipeline.observe_user_message("Actually it was €90.", prior_response=refused.text).not_saved
    assert sorted(_verified(pipeline).values()) == ["€65", "€90"]


@pytest.mark.parametrize("value, wrong, is_clear", [
    ("€0.60", "€0.60", False), ("€0.6", "€0.60", False), ("€0.60", "0.60 EUR", False),
    ("€0.60", "€0.65", True), ("€0.60", "€0.595", True), ("€0.65", "$0.65", True)])
def test_a_correction_that_contradicts_itself_is_not_saved(pipeline, value, wrong, is_clear):
    pipeline.observe_user_message("Actually, it was €0.71.", prior_response=SAID)
    learned = pipeline.observe_user_message(f"Actually it was {value}, not {wrong}.", prior_response=SAID)

    assert bool(learned.not_saved) != is_clear
    assert list(_verified(pipeline).values()) == [value if is_clear else "€0.71"]


@pytest.mark.parametrize("name", ["Apple Inc.", "Apple, Inc.", "Acme Co. Ltd.", "SoftBank Group Corp.", "Smith & Wesson Brands Inc."])
@pytest.mark.parametrize("figure", ["{} EPS", "{} Q3 2024 EPS", "{} EBITDA", "EBITDA of {} (Q3 2024)", "{} Adjusted EPS"])
def test_the_dot_of_a_company_form_does_not_end_the_sentence(pipeline, name, figure):
    when = "" if "2024" in figure else " in Q3 2024"
    said = f"{figure.format(name)} was {{}}{when}."
    pipeline.observe_user_message("Actually, it was €3.", prior_response=said.format("€2"))
    pipeline.observe_user_message(f"Actually, {said.format('€4')}")

    assert list(_verified(pipeline).values()) == ["€4"]
    assert pipeline.check_egress(said.format("€2")).decision == BLOCK
    assert pipeline.check_egress(f"Sure. {said.format('€4')}").decision == ALLOW


def test_a_new_sentence_after_a_company_form_is_one(pipeline):
    pipeline.observe_user_message("Actually, the share price of Nordea is €12.")

    assert pipeline.check_egress(
        "This is owned by Acme Inc. The share price of Nordea is €13.").decision == ASK


@pytest.mark.parametrize("known, unclear, clear", [
    ("€12 million", "€13", "€13 million"), ("€12 million", "€13 billion", "€13 million"),
    ("-€12 million", "€13 million", "-€13 million")])
def test_an_amount_of_another_size_or_sign_is_not_saved_after_a_refusal(pipeline, known, unclear, clear):
    """As after an answer: "€13" can be meant as "€13 million"."""
    said = "Tallink net profit was €10 million in Q3 2024."
    pipeline.observe_user_message(f"Actually, the net profit of Tallink in Q3 2024 was {known}.")
    refused = pipeline.check_egress(said)
    assert refused.decision == BLOCK

    assert pipeline.observe_user_message(f"Actually, it was {unclear}.", prior_response=refused.text).not_saved
    assert list(_verified(pipeline).values()) == [known]
    assert not pipeline.observe_user_message(f"Actually, it was {clear}.", prior_response=refused.text).not_saved
    assert list(_verified(pipeline).values()) == [clear]


@pytest.mark.parametrize("name", [
    "Acme, Inc.", "Shell plc", "Bank of New York Mellon Corp.", "Bank of the Philippine Islands", "Banco de Chile", "Marks & Spencer Plc"])
def test_a_correction_after_a_refusal_works_for_any_name(pipeline, name):
    said = f"The share price of {name} was €70 on {DAY}."
    question = f"What was the share price of {name} on {DAY}?"
    pipeline.observe_user_message("Actually, it was €71.", prior_response=said)

    for number, asked in enumerate(("", question, question.lower()), start=72):
        draft = "It was €70." if asked else said
        refused = pipeline.check_egress(draft, user_message=asked)
        assert refused.decision == BLOCK
        learned = pipeline.observe_user_message(f"Actually, it was €{number}.", prior_response=refused.text)
        assert not learned.not_saved
        assert list(_verified(pipeline).values()) == [f"€{number}"]


# ── Everything else is unclear, however it is worded ─────────────────

def _verified_figures() -> list[tuple[str, str, str]]:
    """Two companies of one name and one other, two figures, two times: the start
    of a sentence, its end, and the right amount."""
    shares = [(f"{who} share price was", f"on {day}")
              for who in ("Porsche AG", "Porsche SE", "Tallink") for day in (DAY, "May 2, 2023")]
    profits = [(f"{who} net profit was", f"in {time}")
               for who in ("Porsche AG", "Porsche SE", "Tallink") for time in ("Q3 2024", "H1 2024")]
    return ([(start, end, f"€{number}") for number, (start, end) in enumerate(shares, 60)]
            + [(start, end, f"€{number} million") for number, (start, end) in enumerate(profits, 10)])


# Each of these can make it another figure, or take it back. None is known to the check.
OTHER_WORDS = [
    "adjusted for the split", "(diluted)", "per ferry", "before tax", "excluding one-offs", "at Nordea",
    "in Helsinki", "or €5", "or so I heard", "if I remember correctly", "roughly", "for the parent",
    "according to one analyst's forecast", "and that is a loss", "– not certain –", "in thousands", "a year later",
    "restated", "ex dividend", "like-for-like", "blorbed", "unlike Porsche SE", "as planned", "?", "/ share",
]


@pytest.mark.parametrize("seed", range(4))
def test_other_words_in_a_sentence_always_make_it_unclear(pipeline, seed):
    """Not one of the words below has a rule of its own."""
    chosen, figures = random.Random(seed), _verified_figures()
    for start, end, value in figures:
        pipeline.observe_user_message(f"Actually, the {start} {value} {end}.", prior_response="")
    before = _verified(pipeline)
    assert sorted(before.values()) == sorted(value for *_, value in figures)

    for _ in range(250):
        start, end, right = chosen.choice(figures)
        value = chosen.choice([right, chosen.choice(figures)[2]])
        plain = f"{start} {value} {end}"
        assert pipeline.check_egress(plain).decision == (ALLOW if value == right else BLOCK), plain

        words, other = plain.split(" "), chosen.choice(OTHER_WORDS)
        # Not between "Porsche" and "AG", nor inside of the day.
        at = chosen.choice([0, start.count(" "), start.count(" ") + 1, len(words) - end.count(" ") - 1, len(words)])
        unclear = " ".join([*words[:at], other, *words[at:]])
        result = pipeline.check_egress(unclear)
        assert result.decision == ASK, unclear

        correction = f"No, the {unclear}"
        for message, answer in (correction, ""), ("Actually, it was €77.", unclear), (
                f"Actually, it was €77 {other}.", plain):
            learned = pipeline.observe_user_message(message, prior_response=answer)
            assert learned is None or learned.not_saved, (message, answer)
        assert _verified(pipeline) == before, unclear


@pytest.mark.parametrize("seed", range(3))
def test_a_correction_changes_only_the_figure_it_is_about(pipeline, seed):
    chosen, held = random.Random(seed), {}
    for number in range(120):
        start, end, value = chosen.choice(_verified_figures())
        value = value.replace("€", f"€{number % 9 + 1}")
        said = f"{start} €{chosen.randint(20, 90)}{' million' if 'million' in value else ''} {end}."
        message, answer = chosen.choice([
            (f"Actually, it was {value}.", said), (f"No, the {start} {value} {end}.", said),
            (f"No, the {start} {value} {end}.", "")])

        assert not pipeline.observe_user_message(message, prior_response=answer).not_saved

        held[start, end] = value
        assert sorted(_verified(pipeline).values()) == sorted(held.values())
        for (start, end), value in held.items():
            assert pipeline.check_egress(f"{start} {value} {end}.").decision == ALLOW


def test_a_company_keeps_its_form_beside_an_and(pipeline):
    for form, value in ("Corp.", "€71"), ("Ltd.", "€72"):
        pipeline.observe_user_message(
            f"Actually, the share price of Acme & Sons {form} on {DAY} was {value}.")

    assert sorted(_verified(pipeline).values()) == ["€71", "€72"]
    for form, decision in ("Corp.", ALLOW), ("Ltd.", BLOCK):
        assert pipeline.check_egress(
            f"The share price of Acme & Sons {form} was €71 on {DAY}.").decision == decision


@pytest.mark.parametrize("note", [
    "This is the operating profit.", "That is the gross one.", "The figure is restated.",
    "Operating profit is meant.", "It excludes the shops."])
def test_a_second_sentence_can_say_that_it_is_another_figure(pipeline, note):
    said = "Tallink net profit was €10 million in Q3 2024."
    pipeline.observe_user_message("Actually, it was €12 million.", prior_response=said)

    assert pipeline.check_egress(f"{said} {note}").decision == ASK
    assert pipeline.observe_user_message(
        "Actually, it was €13 million.", prior_response=f"{said} {note}").not_saved
    assert list(_verified(pipeline).values()) == ["€12 million"]


@pytest.mark.parametrize("draft", [
    "It is {}. I will keep an eye on it.", "The price is {}. It moves a lot these days.", "{}. That is not much.",
    "Tallink is at the harbour.\n\nIt is {}."])
@pytest.mark.parametrize("question", [
    "What is the Tallink share price today?", "What is the Tallink share price?", "what's tallink's share price"])
def test_a_wrong_answer_is_held_back_whatever_is_said_beside_it(pipeline, draft, question):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")

    assert pipeline.check_egress(draft.format("€0.65"), user_message=question).decision == ASK
    right = pipeline.check_egress(draft.format("€0.595"), user_message=question)
    assert (right.text, right.skipped) == (draft.format("€0.595"), True)
    # Another figure than the one that was asked for.
    beside = f"{draft.format('€0.595')} The net profit was €5 million."
    assert pipeline.check_egress(beside, user_message=question).skipped


@pytest.mark.parametrize("question", [
    "", "What is the Tallink share price?", "How is the Tallink share price doing?"])
@pytest.mark.parametrize("draft", [
    "{} is the Tallink share price.", "{} – that's the Tallink share price today.",
    "Tallink's share price trades at {}.", "The latest Tallink share price I found is {}.",
    "The Tallink share price today would be {}.", "Tallink's stock price today, {}, is lower than expected.",
    "The Tallink share price remains {}.", "The Tallink share price equals {}.",
    "The Tallink share price turns out to be {}.", "The Tallink share price is near {}.",
    "The Tallink share price rose to {} today.", "The Tallink share price trades at {}, up from €0.595."])
def test_a_wrong_figure_in_other_words_ends_in_a_question(pipeline, draft, question):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")

    asks = pipeline.check_egress(draft.format("€0.65"), user_message=question)
    assert asks.decision == ASK and "€0.595" in asks.text
    # There is nothing to ask about what is right, or about the figure of another.
    right = draft.format("€0.595")
    assert pipeline.check_egress(right, user_message=question).text == right
    assert pipeline.check_egress(draft.format("€9").replace("Tallink", "Nordea")).skipped


@pytest.mark.parametrize("rest", [
    ", up 3% from the year before", ", compared with €9 a year earlier", " because of weak demand",
    " and €9 in 2022"])
def test_a_comparison_with_another_year_does_not_hide_a_wrong_figure(pipeline, rest):
    pipeline.observe_user_message("Actually, the revenue of Tallink in 2023 was €771 million.")

    asks = pipeline.check_egress(f"Tallink's revenue was €787 million in 2023{rest}.")
    assert asks.decision == ASK and "€771 million" in asks.text
    assert pipeline.check_egress(f"Tallink's revenue was €771 million in 2023{rest}.").skipped
    assert pipeline.check_egress(f"Tallink's revenue was €787 million in 2022{rest}.").skipped


@pytest.mark.parametrize("draft", [
    "It remains {}.", "It's currently trading at {}.", "The current share price remains {}.", "Tallink shares trade at {}.",
    "I looked it up and it is {}.", "The price per share is {}."])
def test_an_answer_in_other_words_is_about_what_was_asked_for(pipeline, draft):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")
    question = "What is the Tallink share price today?"

    assert pipeline.check_egress(draft.format("€0.65"), user_message=question).decision == ASK
    assert pipeline.check_egress(draft.format("€0.595"), user_message=question).skipped
    assert pipeline.check_egress(draft.format("€0.65"), user_message="How are you?").skipped


@pytest.mark.parametrize("draft", [
    "It is €0.65. Nordea share price is €0.595.", "It is €0.65, not €0.595.",
    "It is €0.65. I paid €0.595 for a ticket.", "The price per share is €0.65. A ticket costs €0.595.",
    "The price per share is €0.65. A ticket is €0.595.", "The market price is €0.65.",
    "Tallink shares trade at €0.65. Tallink ticket is €0.595.",
    "Tallink shares trade at €0.65. Tallink's stock photo costs €0.595.",
    "Tallink shares trade at €0.65. Nordea trades at €0.595.",
    "It is €0.595. It is now €0.65.", "A Tallink share currently costs €0.65.", "Tallink hit €0.65.",
    "The stock goes for €0.65.",
    "Tallink shares trade at €0.65. It costs €0.595 to park.",
    "Tallink shares trade at €0.65. €0.595 is what a ticket costs.",
    "I found €0.65.", "Closing price: €0.65.", "Today: €0.65.", "My data says it is €0.65.",
    "A ticket costs €0.595. Tallink ticker trades at €0.65.",
    "A ticket costs €0.595. Tallink Grupp shares are trading at €0.65.",
    "The Tallink (TAL1T) share price is €0.65.", "Tallink (TAL1T)'s share price is €0.65.", "Tallink (TAL1T) share price is €0.65. It was €0.595.",
    "Tallink, Inc. share price is €0.65. I paid €0.595 for a ticket.",
    "It is €0.65. The Tallink net profit was €0.595 in Q3 2024."])
def test_the_known_amount_as_another_figure_does_not_excuse_a_wrong_one(pipeline, draft):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")

    asks = pipeline.check_egress(draft, user_message="What is the Tallink share price today?")
    assert asks.decision == ASK


@pytest.mark.parametrize("said, value_of", [
    ("the Porsche share price was €85", {}), ("the Porsche AG share price was €85", {"ag": "€85"}),
    ("the share price of Porsche SE was €60", {"se": "€60"})])
def test_a_name_that_the_answer_gives_to_two_companies_is_unclear(pipeline, said, value_of):
    before = f"The Porsche AG share price was €80 on {DAY}. The Porsche SE share price was €65 on {DAY}."
    learned = pipeline.observe_user_message(f"Actually, {said} on {DAY}.", prior_response=before)

    assert bool(learned.not_saved) == (not value_of)
    assert {key.split("::")[-1]: value for key, value in _verified(pipeline).items()} == value_of


@pytest.mark.parametrize("draft", [
    "The Tallink share price fell by €0.02 today.", "The Tallink share price is up €0.02.",
    "The Tallink share price rose from €0.58 to €0.595.", "The Tallink share price is €0.595, not €0.65.",
    "The Tallink share price isn't €0.65 but €0.595.", "The Tallink share price of €0.65 I gave was wrong.",
    "The Tallink share price is €0.595. It also pays a dividend of €0.06.",
    "The Tallink share price is €0.595, after €0.65 last year.",
    "Shares are at €0.595 now. It opened at €0.58.",
    "Tallink shares currently trade at €0.595. It opened at €0.58.",
    "€0.595 is the Tallink share price. It opened at €0.58.",
    "Tallink is trading at €0.595 on Nasdaq Baltic, up 1%. It opened at €0.58.",
    "One share costs €0.595. A ticket costs €45.", "I can't look it up. A ticket costs €45.", "A ticket costs €45. One share costs €0.595.",
    "It opened at €0.58 and now trades at €0.595.", "Nordea trades at €9.10. Tallink trades at €0.595.",
    "Unlike Tallink, Nordea trades at €9.10. The price of Tallink shares is €0.595.",
    "The Tallink share price is not trading at €0.65.", "The Tallink share price is NOT €0.65.",
    "The Tallink share price isn't currently trading at €0.65.", "€0.65 is not the Tallink share price.",
    "The Tallink share price is below €0.65.", "The Tallink share price is at least €0.50.",
    "The Tallink share price is between €0.55 and €0.65.", "The Tallink share price cannot be €0.65.",
    "The Tallink share price rose €0.05.", "The Tallink share price dropped below €0.65.",
    "The Tallink share price is about €0.65.", "The Tallink share price will be €0.65.",
    "The Tallink share price must stay above €0.50 for the bonus.", "Is the Tallink share price €0.65?",
    "If the Tallink share price is €0.65, you pay €65 for 100."])
@pytest.mark.parametrize("question", ["", "What is the Tallink share price today?"])
def test_a_change_or_a_withdrawn_figure_is_no_claim(pipeline, draft, question):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")

    assert pipeline.check_egress(draft, user_message=question).text == draft


@pytest.mark.parametrize("draft, question", [
    ("Tickets cost €45 and the ferry leaves at 9.", "What does a ticket to Helsinki cost?"),
    ("Your invoice of €120 was paid yesterday.", "Did they pay?"),
    ("The budget is €2 million. We should discuss it on Monday.", "What is the budget?"),
    ("Tallink has 14 ferries. A cabin costs from €80.", "Tell me about Tallink's ferries."),
    ("Nothing new.", "What was the Tallink share price on April 14, 2022?"),
])
def test_ordinary_text_with_amounts_is_left_alone(pipeline, draft, question):
    pipeline.observe_user_message("Actually, it was €0.595.", prior_response=SAID)
    result = pipeline.check_egress(draft, user_message=question)

    assert (result.text, result.skipped) == (draft, True)


# ── The user is told ─────────────────────────────────────────────────

def _reply(message: str, prior: str, draft: str = "All right.") -> str:
    """What the user gets for a message, by the two calls of the chat handler."""
    bridge.observe_user_correction(message, prior_response=prior)
    return bridge.ground_response(draft, user_message=message)


def test_the_reply_says_that_a_correction_was_not_saved(pipeline):
    unclear = SAID.replace("was", "was, adjusted for the split,")
    first = _reply("actually it was €0.595", unclear)

    assert first.startswith("Not saved: I haven't saved your correction (€0.595), because I can't tell")
    assert first.endswith("\n\nAll right.") and _verified(pipeline) == {}
    # What it asks for is what helps.
    assert _reply(f"Actually, the share price of Tallink on {DAY} was €0.595.", first) == "All right."
    assert list(_verified(pipeline).values()) == ["€0.595"]


def test_what_the_notice_asks_for_is_always_understood(pipeline):
    for who, what, wrong, right, when, _ in FIGURES:
        name = f"{who} Tallinna Kaubamaja International" if who == "Tallink" else who
        notice = _reply(f"actually it was {right}", f"{who} {what} was {wrong}, restated, {when}.")
        assert f"your correction ({right})" in notice and f"was {right}.”" in notice
        assert _reply(f"Actually, the {what} of {name} {when} was {right}.", notice) == "All right."
    assert list(_verified(pipeline).values()) == [right for _, _, _, right, _, _ in FIGURES]


def test_the_reply_says_that_there_are_several_companies_of_that_name(pipeline):
    for form in "AG", "SE":
        _reply("actually it was €85", SAID.replace("Tallink", f"Porsche {form}"))

    reply = _reply("actually it was €70", SAID.replace("Tallink", "Porsche"))

    assert "because I have verified figures for several companies of that name" in reply
    assert _reply(f"Actually, the share price of Porsche SE on {DAY} was €70.", reply) == "All right."
    assert list(_verified(pipeline).values()) == ["€85", "€70"]


def test_the_reply_says_that_storing_a_correction_failed(pipeline, monkeypatch):
    def fails(*_what: object, **_more: object) -> None:
        raise OSError("no database")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline.beliefs, "replace", fails)
        reply = _reply("actually it was €0.595", SAID, draft=SAID.replace("Tallink", "The Tallink"))

    assert "because storing it failed. Please tell me again later, in one sentence with" in reply
    # The answer after the notice says which figure it is.
    assert _reply("actually it was €0.595", reply) == "All right."
    assert list(_verified(pipeline).values()) == ["€0.595"]


def test_a_correction_repeated_after_a_notice_is_never_dropped_in_silence(pipeline, monkeypatch):
    def fails(*_what: object, **_more: object) -> None:
        raise OSError("no database")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline.beliefs, "replace", fails)
        reply = _reply("actually it was €0.595", SAID)
    for _ in range(2):
        reply = _reply("actually it was €0.595", reply)
        assert reply.startswith("Not saved: ") and "Please write it in one sentence" in reply
    assert not _verified(pipeline)

    assert _reply(f"Actually, the share price of Tallink on {DAY} was €0.595.", reply) == "All right."
    assert list(_verified(pipeline).values()) == ["€0.595"]


@pytest.mark.parametrize("message, prior", [
    ("actually it was €0.595", SAID),                         # saved
    ("No, it was €80.", "The hotel costs €70 a night."),      # no figure that is kept here
    ("Thanks! What about Nordea?", SAID),
    ("No, I don't think it was €0.65.", SAID),
    ("No, are you sure, was it €0.65?", SAID),
    ("No, are you sure, it was €0.65?", SAID),
    ("Actually, I have no more than €500.", "Shall I book it?"),
    ("", SAID),
])
def test_other_messages_get_no_notice(pipeline, message, prior):
    assert _reply(message, prior) == "All right."


def test_a_notice_is_given_once_and_only_to_its_own_message(pipeline):
    unclear = SAID.replace("was", "was, adjusted for the split,")
    bridge.observe_user_correction("actually it was €0.595", prior_response=unclear)
    assert bridge.ground_response("Hello.", user_message="hi") == "Hello."
    assert bridge.ground_response("Hello.", user_message="actually it was €0.595") == "Hello."

    assert _reply("actually it was €0.595", unclear).startswith("Not saved")
    assert bridge.ground_response("Hello.", user_message="actually it was €0.595") == "Hello."


def test_two_messages_at_once_keep_their_notices_apart(pipeline):
    """Each message is handled in a task of its own, as in the gateway. They have
    the same words, and only one of them could not be saved."""
    message, unclear = "actually it was €0.595", SAID.replace("was", "was, adjusted for the split,")

    async def handle(prior: str, turns: int) -> str:
        bridge.observe_user_correction(message, prior_response=prior)
        for _ in range(turns):
            await asyncio.sleep(0)
        return bridge.ground_response(f"Answer {turns}.", user_message=message)

    async def handle_all() -> list[str]:
        return await asyncio.gather(*(
            asyncio.create_task(handle(unclear if number % 2 else SAID, 20 - number)) for number in range(20)))

    for number, reply in enumerate(asyncio.run(handle_all())):
        assert reply.startswith("Not saved") == bool(number % 2)
        assert reply.endswith(f"Answer {20 - number}.")


# ── When the check fails ─────────────────────────────────────────────

NOT_CHECKED = "Not checked: I couldn't compare the figures in this answer with what I have verified.\n\n"


def _fails(*_what: object, **_more: object) -> None:
    raise RuntimeError("broken")


@pytest.mark.parametrize("draft, has_figures", [
    (SAID, True), ("Tickets cost 45 EUR.", True), ("Tickets cost 45eur each.", True),
    ("Hello, how can I help?", False), ("I found 3 articles.", False),
])
def test_an_answer_says_that_its_figures_were_not_checked(pipeline, monkeypatch, draft, has_figures):
    monkeypatch.setattr(pipeline_module, "extract_claims", _fails)
    expected = NOT_CHECKED + draft if has_figures else draft
    assert bridge.ground_response(draft, user_message="hi") == expected

    monkeypatch.setattr(pipeline, "check_egress", _fails)
    assert bridge.ground_response(draft, user_message="hi") == expected


def test_without_the_beliefs_no_figure_is_passed_off_as_checked(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.beliefs, "find_all_of", _fails)

    dated = pipeline.check_egress(SAID)
    assert dated.decision == ASK and "I can't read my verified figures" in dated.text
    undated = "Tallink's share price is €0.65."
    assert bridge.ground_response(undated, user_message="hi") == NOT_CHECKED + undated
    assert bridge.ground_response("Tickets cost €45.", user_message="hi") == "Tickets cost €45."


def test_one_figure_that_was_not_checked_is_enough_for_the_notice(pipeline, monkeypatch):
    pipeline.observe_user_message("Actually, it was €0.595.", prior_response=SAID)
    find = pipeline.beliefs.find_all_of
    monkeypatch.setattr(
        pipeline.beliefs, "find_all_of", lambda name: find(name) if name == "tallink" else _fails())
    right, undated = SAID.replace("€0.65", "€0.595"), "Nordea revenue was €5 million in 2023."

    assert bridge.ground_response(right, user_message="hi") == right
    both = f"{right} Let me know if you need more details. " + "Thanks. " * 20 + undated
    assert bridge.ground_response(both, user_message="hi") == NOT_CHECKED + both
    # What is refused is not sent, so there is nothing to add.
    assert not bridge.ground_response(both.replace("€0.595", "€0.65"), user_message="hi").startswith("Not checked")


def test_when_switched_off_nothing_is_said(pipeline, monkeypatch):
    pipeline.config.enabled = False
    monkeypatch.setattr(pipeline_module, "extract_claims", _fails)

    assert _reply("actually it was €0.595", SAID, draft=SAID) == SAID


SAID_OF_THE_SHARE = [
    "Tallink is at {}.", "Tallink trades at {}.", "Tallink shares closed at {} today.",
    "Tallink's shares are now worth {}.", "The stock is at {}.", "I looked it up and it is {}.",
    "Yahoo Finance says {}.", "The price per share is {}.", "The latest quote is {}.",
    "Closing price: {}.", "The market price is {}.", "Right now you pay {} a share.",
    "Tallink (TAL1T) is trading at {}.", "The company's shares are at {}.", "It's at {}.",
    "It remains {}.", "The verified price is {}.", "Today's price is {}.", "Currently at {}.", "{}. That is not much."]


@pytest.mark.parametrize("said", SAID_OF_THE_SHARE)
def test_only_the_share_price_itself_excuses_another_amount(pipeline, said):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")

    question = "What is the Tallink share price today?"

    def check(*sentences: str) -> list[GroundingDecision]:
        return [pipeline.check_egress(" ".join(order), user_message=question).decision
                for order in (sentences, sentences[::-1])]

    for another in (
            "It opened at €0.58.", "The day's high was €0.61.", "It was €0.58 before.",
            "A ticket costs €45. It is €50 at the door.", "Nordea rose, too. It is €9.10."):
        assert check(said.format("€0.595"), another) == [GroundingDecision.ALLOW] * 2, another
    for another in (
            "A ticket costs €0.595.", "Tallink ticket is €0.595.", "It costs €0.595 to park.",
            "Its stock photo costs €0.595.", "Nordea trades at €0.595.", "Nordea's share price is €0.595.",
            "The ticket price is €0.595.", "€0.595 is what a ticket costs.", "Nordea shares are at €0.595.",
            "Nordea stock closed at €0.595.", "Shares of Nordea are at €0.595."):
        assert check(said.format("€0.65"), another) == [ASK] * 2, another


@pytest.mark.parametrize("draft", [
    "It closed at {} yesterday, up 3%.", "Yesterday it closed at {}, up 3%.", "Yesterday's close was {}, up 3%.",
    "It closed at {} (yesterday), up 3%.", "It closed yesterday at {}, up 3%.",
    "Tallink shares closed at {} yesterday, up 3%.", "The last close, {} yesterday, was a high."])
def test_a_guessed_figure_is_of_the_day_beside_its_amount(pipeline, draft):
    question = "What is the Tallink share price today?"
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.65.")
    assert pipeline.check_egress(draft.format("€0.60"), user_message=question).skipped

    pipeline.observe_user_message("Actually, the share price of Tallink was €0.595 yesterday.")
    assert pipeline.check_egress(draft.format("€0.65"), user_message=question).decision == ASK
    assert pipeline.check_egress(draft.format("€0.595"), user_message=question).skipped
    # "Since yesterday" is not the day of the amount.
    assert pipeline.check_egress(
        "It is €0.595, up 3% since yesterday.", user_message=question).decision == ASK


def test_a_fuller_form_is_of_the_company_when_a_shorter_one_is_unclear(pipeline):
    pipeline.observe_user_message(f"Actually, the share price of Acme Co. on {DAY} was €71.")
    for form in "Co. Ltd.", "Co. Inc.":
        pipeline.observe_user_message(f"Actually, the net profit of Acme {form} in 2023 was €10 million.")
    assert len(_verified(pipeline)) == 3

    assert not pipeline.observe_user_message(
        "Actually, the net profit of Acme Ltd. in 2023 was €12 million.").not_saved

    assert sorted(_verified(pipeline).values()) == ["€10 million", "€12 million", "€71"]
    assert pipeline.observe_user_message(
        "Actually, the net profit of Acme in 2023 was €13 million.").not_saved


@pytest.mark.parametrize("said", [
    "It is priced at", "It is currently priced at", "It is now quoted at", "It is changing hands at", "It's going for",
    "The stock sits at", "The stock comes in at", "A Tallink share sells for", "A Tallink share fetches",
    "Tallink goes for", "Tallink shares change hands at", "Tallink shares are selling for", "Shares hover at",
    "Yahoo Finance has it at", "You can buy it for", "Buyers pay", "The quote reads"])
def test_a_second_present_price_is_asked_about_whatever_its_verb(pipeline, said):
    _check_second_price(pipeline, said)


@pytest.mark.parametrize("said", [
    "It is certainly", "It is in fact", "In fact, it is", "Clearly it is", "It is, of course,", "It is as expected",
    "It is by now", "It is once again", "The price is no doubt", "Tallink shares also trade at", "The stock again costs",
    "Tallink's certainly at", "That's", "I can confirm it is", "On Nasdaq Baltic it is", "The exact price is",
    "The company's share price is", "Correction: it is", "That makes it", "The shares rose. They cost"])
def test_a_second_present_price_is_asked_about_whatever_stands_around_it(pipeline, said):
    _check_second_price(pipeline, said)


def _check_second_price(pipeline, said):
    question = "What is the Tallink share price today?"
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")
    for draft in f"{said} €0.65. Tallink shares trade at €0.595.", f"It is €0.595. {said} €0.65.":
        assert pipeline.check_egress(draft, user_message=question).decision == ASK, draft
    for joined in "; ", ", and ", " but ", " – ":
        draft = f"It is €0.595{joined}the price is certainly €0.65."
        assert pipeline.check_egress(draft, user_message=question).decision == ASK, draft
    assert pipeline.check_egress(
        f"{said} €0.595. Tallink shares trade at €0.595.", user_message=question).skipped


@pytest.mark.parametrize("other", [
    "It opens at €0.58.", "It peaks at €0.61.", "It was priced at €0.58 before.", "It is projected at €0.80.",
    "It is aiming for €0.80.", "It has a low of €0.57.", "It pays €0.06 a year.", "It asks for €5 million.",
    "Its bonds trade at €98.", "Tallink is known for €45 cruises.", "Support sits at €0.57.",
    "Viking Line is priced at €19.", "A cabin goes for €45.", "It is worth €450 million.", "It is €0.02 up.",
    "It is certainly paying €0.06.", "It is €0.595 instead of €0.65.", "It is €0.02 cheaper than last week.",
    "Tallink's dividend is €0.06 per share.", "Its tickets are popular. They cost €45.", "With tax it is €0.72.",
    "Tallink cruises are €45.", "The dividend is certainly €0.06.", "That is €5.95 in total.",
    "Tallink's rival is at €19.", "This is due to €5 million in costs.", "Analysts say it is worth €0.80."])
def test_another_amount_beside_the_right_price_is_left_alone(pipeline, other):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")
    for draft in f"It is €0.595. {other}", f"{other} Tallink shares trade at €0.595.":
        assert pipeline.check_egress(
            draft, user_message="What is the Tallink share price today?").skipped, draft


@pytest.mark.parametrize("question", ["What is the Tallink share price today?", "What is the Tallink share price?"])
@pytest.mark.parametrize("draft", [
    "Tallink share price is {}, up 3% since yesterday.", "It is {}, up from yesterday.",
    "The share price is {} (up 3% since yesterday).", "Tallink shares are {}, 3% more than yesterday.",
    "The share price is {}, down 2% compared with yesterday.", "Up 3% since yesterday, it is {}.",
    "Tallink share price is and remains {}.", "The share price rose and now costs {}."])
def test_a_day_that_is_only_compared_with_is_not_the_day_of_the_amount(pipeline, draft, question):
    pipeline.observe_user_message("Actually, the share price of Tallink was €0.65 yesterday.")
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")
    assert pipeline.check_egress(draft.format("€0.65"), user_message=question).decision == ASK
    assert pipeline.check_egress(draft.format("€0.595"), user_message=question).skipped


@pytest.mark.parametrize("day", ["yesterday", "on Monday", "last week", "in 2018"])
def test_an_undated_question_is_not_held_against_the_price_of_another_day(pipeline, day):
    pipeline.observe_user_message("Actually, the share price of Tallink is €0.595.")
    assert pipeline.check_egress(
        f"It closed at €0.65 {day}, up 3%.", user_message="What is the Tallink share price?").skipped


def test_was_gives_the_value_of_a_past_year(pipeline):
    question = "What was Tallink's net profit in 2023?"
    pipeline.observe_user_message("Actually, the net profit of Tallink in 2023 was €13 million.")
    for draft in "It was €15 million. Net profit was €13 million.", "It came to €13 million. It was €15 million.":
        assert pipeline.check_egress(draft, user_message=question).decision == ASK, draft
    for other in "It was €10 million in 2022.", "It was €10 million the year before.", "Revenue was €800 million.":
        decision = pipeline.check_egress(f"It was €13 million. {other}", user_message=question).decision
        assert decision == ALLOW, other


@pytest.mark.parametrize("one, other", [
    ("Porsche AG", "Porsche SE"), ("SoftBank Corp.", "SoftBank Group Corp."), ("Tallink Grupp AS", "Tallink Holding Oyj")])
@pytest.mark.parametrize("draft", [
    "{} trades at {}.", "{} is priced at {}, up 3%.", "Shares of {} are at {}.", "{} as of today trades at {}."])
def test_a_company_of_another_form_is_held_against_its_own_price(pipeline, one, other, draft):
    pipeline.observe_user_message(f"Actually, the {one} share price is €85.")
    pipeline.observe_user_message(f"Actually, the {other} share price is €65.")
    question = f"What is the {one} share price today?"
    for company, right, wrong in (one, "€85", "€65"), (other, "€65", "€85"):
        assert pipeline.check_egress(draft.format(company, right), user_message=question).skipped, company
        assert pipeline.check_egress(draft.format(company, wrong), user_message=question).decision == ASK, company


def test_an_unclear_figure_is_not_said_to_be_unknown(pipeline):
    pipeline.observe_user_message("Actually, the share price of Tallink on April 14, 2022 was €0.60.")
    unclear = pipeline.check_egress(
        "Tallink was worth €450 million on April 14, 2022.",
        user_message="What was the Tallink share price on April 14, 2022?")
    assert unclear.decision == ASK and "€450" not in unclear.text
    assert "I can't match my draft to a verified figure for share price" in unclear.text
    unknown = pipeline.check_egress("The share price of Tallink on April 15, 2022 was €0.61.")
    assert unknown.decision == ASK and "I don't have a verified figure for Tallink's share price" in unknown.text
