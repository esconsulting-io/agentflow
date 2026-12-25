"""High-signal coverage for importing the existing local eval format."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval.import_question_sets import load_question_set

PROJECT_ROOT = Path(__file__).resolve().parents[4]


def test_load_question_set_imports_standalone_reference_pairs_and_skips_missing_answers(tmp_path) -> None:
    dataset_file = tmp_path / "support.json"
    dataset_file.write_text(
        json.dumps(
            [
                {
                    "id": "first",
                    "source_conversation_id": "conversation-1",
                    "turns": [{"user_message": "First question", "reference_response": "First answer"}],
                },
                {
                    "id": "unanswered",
                    "source_conversation_id": "conversation-2",
                    "turns": [{"user_message": "No expected answer", "reference_response": ""}],
                },
                {
                    "id": "second",
                    "source_conversation_id": "conversation-3",
                    "turns": [{"user_message": "Second question", "reference_response": "Second answer"}],
                },
            ]
        ),
        encoding="utf-8",
    )

    question_set, skipped = load_question_set(dataset_file)

    assert question_set.name == "support"
    assert [[(turn.question, turn.expected_answer) for turn in item.turns] for item in question_set.questions] == [
        [("First question", "First answer")],
        [("Second question", "Second answer")],
    ]
    assert skipped == 1


def test_load_question_set_imports_a_multi_turn_scenario_as_one_question(tmp_path) -> None:
    dataset_file = tmp_path / "multi_turn.json"
    dataset_file.write_text(
        json.dumps(
            [
                {
                    "id": "follow_up",
                    "source_conversation_id": "conversation",
                    "turns": [
                        {"user_message": "Remember 17.", "reference_response": "I will remember 17."},
                        {"user_message": "What number?", "reference_response": "17."},
                    ],
                },
                {
                    "id": "standalone",
                    "source_conversation_id": "other-conversation",
                    "turns": [{"user_message": "What is 2 + 2?", "reference_response": "4"}],
                },
            ]
        ),
        encoding="utf-8",
    )

    question_set, skipped = load_question_set(dataset_file)

    assert question_set is not None
    assert [[(turn.question, turn.expected_answer) for turn in item.turns] for item in question_set.questions] == [
        [("Remember 17.", "I will remember 17."), ("What number?", "17.")],
        [("What is 2 + 2?", "4")],
    ]
    assert skipped == 0


def test_load_demo_dataset_binds_its_registered_eval_environment() -> None:
    question_set, skipped = load_question_set(
        PROJECT_ROOT / "agentflow_core/bundled/eval_datasets/local/demo_smoke.json"
    )

    assert question_set is not None
    assert question_set.eval_environment == "demo"
    assert [[(turn.question, turn.expected_answer) for turn in item.turns] for item in question_set.questions] == [
        [
            (
                "Read the wiki page projects/launch.md and briefly summarize the launch checklist.",
                "The launch checklist is to finalize release notes, run an accessibility smoke test, and publish the "
                "customer announcement.",
            )
        ]
    ]
    assert skipped == 1


def test_load_question_set_rejects_source_text_that_would_violate_api_contract(tmp_path) -> None:
    dataset_file = tmp_path / "invalid.json"
    dataset_file.write_text(
        json.dumps(
            [
                {
                    "id": "invalid",
                    "source_conversation_id": "conversation",
                    "turns": [{"user_message": "Question", "reference_response": " Answer"}],
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="invalid reference_response"):
        load_question_set(dataset_file)
