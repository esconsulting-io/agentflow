"""High-signal coverage for importing the existing local eval format."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval.import_question_sets import load_question_set

PROJECT_ROOT = Path(__file__).resolve().parents[4]


def test_load_question_set_preserves_reference_pairs_and_skips_missing_answers(tmp_path) -> None:
    dataset_file = tmp_path / "support.json"
    dataset_file.write_text(
        json.dumps(
            [
                {
                    "id": "first",
                    "source_conversation_id": "conversation",
                    "turns": [
                        {"user_message": "First question", "reference_response": "First answer"},
                        {"user_message": "No expected answer", "reference_response": ""},
                        {"user_message": "Second question", "reference_response": "Second answer"},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    question_set, skipped = load_question_set(dataset_file)

    assert question_set.name == "support"
    assert [(item.question, item.expected_answer) for item in question_set.questions] == [
        ("First question", "First answer"),
        ("Second question", "Second answer"),
    ]
    assert skipped == 1


def test_load_demo_dataset_binds_its_registered_eval_environment() -> None:
    question_set, skipped = load_question_set(PROJECT_ROOT / "eval_datasets/local/demo_smoke.json")

    assert question_set is not None
    assert question_set.eval_environment == "demo"
    assert [(item.question, item.expected_answer) for item in question_set.questions] == [
        (
            "Read the wiki page projects/launch.md and briefly summarize the launch checklist.",
            "The launch checklist is to finalize release notes, run an accessibility smoke test, and publish the "
            "customer announcement.",
        )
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
