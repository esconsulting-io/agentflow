"""High-signal coverage for importing the existing local eval format."""

from __future__ import annotations

import json

import pytest

from scripts.eval.import_question_sets import load_question_set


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
