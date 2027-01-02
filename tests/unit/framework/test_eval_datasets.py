from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentflow_core.evals.datasets import (
    EvaluationQuestionInput,
    QuestionTurn,
    load_answered_questions,
    split_question_scenarios,
)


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

    questions, excluded = split_question_scenarios(dataset)

    assert questions == [
        EvaluationQuestionInput(
            scenario_id="one", turns=[QuestionTurn(question="What is 2 + 2?", expected_answer="4")]
        ),
        EvaluationQuestionInput(
            scenario_id="two",
            turns=[
                QuestionTurn(question="Remember 17.", expected_answer="I will remember 17."),
                QuestionTurn(question="What number?", expected_answer="17."),
            ],
        ),
    ]
    assert [case.id for case in excluded] == ["unanswered-later-turn", "unanswered-only-turn", "no-turns"]
    assert [(turn.user_message, turn.reference_response) for turn in excluded[0].turns] == [
        ("Find Acme.", "Acme Corp."),
        ("Draft an email.", ""),
    ]


def test_loader_preserves_scenario_and_turn_constraints(tmp_path: Path) -> None:
    from agentflow_core.agent_request_options import AGENT_REQUEST_MESSAGE_MAX_CHARS
    from agentflow_core.app.endpoints.eval_run_responses import EvaluationSavedQuestionTurn

    dataset = tmp_path / "scenarios.json"
    scenario = _scenario("source-id", ("Read the account.", "Its owner is Alex."))
    scenario["eval_environment"] = "demo"
    scenario["turns"][0].update(
        turn_id="read-1", required_tool_calls=["get_account"], forbidden_tool_calls=["send_email"]
    )
    dataset.write_text(json.dumps([scenario]), encoding="utf-8")
    questions, excluded = load_answered_questions(dataset)
    assert excluded == 0
    assert questions[0].model_dump(exclude_defaults=True) == {
        "scenario_id": "source-id",
        "eval_environment": "demo",
        "turns": [
            {
                "question": "Read the account.",
                "expected_answer": "Its owner is Alex.",
                "turn_id": "read-1",
                "required_tool_calls": ["get_account"],
                "forbidden_tool_calls": ["send_email"],
            }
        ],
    }
    turn = questions[0].turns[0].model_dump()
    assert EvaluationSavedQuestionTurn.model_validate(turn).model_dump() == turn
    for invalid in (
        {"turn_id": " padded "},
        {"required_tool_calls": [" get_account"]},
        {"required_tool_calls": ["get_account", "get_account"]},
        {"forbidden_tool_calls": ["send_email", "send_email"]},
        {"required_tool_calls": ["send_email"]},
    ):
        for model in (QuestionTurn, EvaluationSavedQuestionTurn):
            with pytest.raises(ValueError):
                model.model_validate({**turn, **invalid})
    for field in ("question", "expected_answer"):
        for value in (" padded ", "x" * (AGENT_REQUEST_MESSAGE_MAX_CHARS + 1)):
            with pytest.raises(ValueError):
                EvaluationSavedQuestionTurn.model_validate({**turn, field: value})


def test_loader_rejects_unstripped_text_on_any_turn(tmp_path: Path) -> None:
    dataset = tmp_path / "scenarios.json"
    dataset.write_text(
        json.dumps([_scenario("padded", ("Find Acme.", "Acme Corp."), ("Draft an email.", " A draft."))]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="invalid reference_response"):
        load_answered_questions(dataset)


def test_loader_refuses_to_drop_historical_tool_argument_predicates(tmp_path: Path) -> None:
    dataset = tmp_path / "selection.json"
    scenario = _scenario("typed-probe", ("Compute the power.", "343"))
    scenario["turns"][0]["required_tool_arguments"] = {
        "calculator": {"type": "object", "properties": {"operator": {"const": "^"}}}
    }
    dataset.write_text(json.dumps([scenario]))

    with pytest.raises(ValueError, match="tool-argument predicates that product question sets cannot carry"):
        load_answered_questions(dataset)
