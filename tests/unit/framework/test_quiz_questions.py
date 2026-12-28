"""Saved quizzes retain the supplied key for each interaction, without persisting a learner's attempt."""

from pydantic import ValidationError
import pytest

from agentflow_core.artifacts.inline_visuals import QuizContent

CHOICES = ["First", "Second", "Third"]
QUESTIONS = [
    {"options": CHOICES, "correct": 0},
    {"type": "multiple_select", "options": CHOICES, "correct": [0, 2]},
    {"type": "true_false", "correct": False},
    {"type": "fill_blank", "correct": "Orion"},
    {"type": "short_answer", "correct": "The Moon blocked the signal."},
    {"type": "numeric", "correct": 0},
    {"type": "matching", "options": CHOICES, "matches": ["Two", "Three", "One"], "correct": [2, 0, 1]},
    {"type": "ordering", "options": CHOICES, "correct": [1, 0, 2]},
]


def test_mixed_quiz_preserves_legacy_choices_and_typed_answer_keys() -> None:
    data = {"questions": [{"question": "Try this", **item} for item in QUESTIONS]}
    saved = QuizContent.model_validate(data)
    assert (
        QuizContent.model_validate_json(saved.model_dump_json(exclude_unset=True)).model_dump(exclude_unset=True)
        == data
    )


@pytest.mark.parametrize(
    "item",
    [
        {"options": CHOICES, "correct": True},
        {"type": "true_false", "correct": 1},
        {"type": "numeric", "correct": "2"},
        {"type": "fill_blank", "correct": " "},
        {"type": "multiple_select", "options": CHOICES, "correct": [1, 1]},
        {"type": "multiple_select", "options": CHOICES, "correct": [0, 3]},
        {"type": "ordering", "options": CHOICES, "correct": [0, 1]},
        {"type": "matching", "options": CHOICES, "matches": ["One", "Two"], "correct": [0, 1, 2]},
        {"type": "matching", "options": CHOICES, "matches": CHOICES, "correct": [0, 0, 2]},
        {"type": "short_answer", "correct": "Yes", "response": "No"},
    ],
)
def test_quiz_rejects_ambiguous_or_unusable_answers(item: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        QuizContent.model_validate({"questions": [{"question": "Try this", **item}]})
