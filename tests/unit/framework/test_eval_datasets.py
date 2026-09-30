from __future__ import annotations

import json
from pathlib import Path

import pytest

from framework.evals.datasets import QuestionTurn, load_answered_questions

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _scenario(scenario_id: str, *turns: tuple[str, str]) -> dict:
    return {
        "id": scenario_id,
        "source_conversation_id": f"conversation-{scenario_id}",
        "turns": [{"user_message": message, "reference_response": reference} for message, reference in turns],
    }


def test_loader_keeps_every_fully_answered_scenario_as_ordered_turns_and_counts_the_rest(tmp_path: Path) -> None:
    """Fails when a fully answered multi-turn scenario is left out, its turns are flattened or reordered, or a
    scenario with an unanswered turn is packaged instead of counted."""
    dataset = tmp_path / "scenarios.json"
    dataset.write_text(
        json.dumps(
            [
                _scenario("one", ("What is 2 + 2?", "4")),
                _scenario("two", ("Remember 17.", "I will remember 17."), ("What number?", "17.")),
                _scenario("unanswered-later-turn", ("Find Acme.", "Acme Corp."), ("Draft an email.", "")),
                _scenario("unanswered-only-turn", ("No reference.", "")),
                {"id": "no-turns", "source_conversation_id": "conversation-empty", "turns": []},
            ]
        ),
        encoding="utf-8",
    )

    questions, excluded = load_answered_questions(dataset)

    assert questions == [
        (QuestionTurn(question="What is 2 + 2?", expected_answer="4"),),
        (
            QuestionTurn(question="Remember 17.", expected_answer="I will remember 17."),
            QuestionTurn(question="What number?", expected_answer="17."),
        ),
    ]
    assert excluded == 3


def test_loader_rejects_unstripped_text_on_any_turn(tmp_path: Path) -> None:
    dataset = tmp_path / "scenarios.json"
    dataset.write_text(
        json.dumps([_scenario("padded", ("Find Acme.", "Acme Corp."), ("Draft an email.", " A draft."))]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="invalid reference_response"):
        load_answered_questions(dataset)
