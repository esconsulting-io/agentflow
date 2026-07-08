from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from framework.models.question_models import QuestionItem, QuestionOption
from framework.services.question_manager import QuestionManager

pytestmark = [pytest.mark.unit]


def test_question_item_allows_freeform_without_options():
    question = QuestionItem(id=" account ", prompt=" Account name? ", allow_freeform=True)

    assert question.id == "account"
    assert question.prompt == "Account name?"
    assert question.options == []


def test_question_item_requires_two_options_for_choice_only_questions():
    with pytest.raises(ValidationError, match="at least 2 options"):
        QuestionItem(
            id="choice",
            prompt="Pick one",
            options=[QuestionOption(id="a", label="A")],
        )


def test_question_item_rejects_duplicate_option_ids():
    with pytest.raises(ValidationError, match="option ids must be unique"):
        QuestionItem(
            id="choice",
            prompt="Pick one",
            options=[
                QuestionOption(id="a", label="A"),
                QuestionOption(id="a", label="Also A"),
            ],
        )


def test_question_manager_accepts_freeform_answer_without_options():
    request = SimpleNamespace(questions=[QuestionItem(id="account", prompt="Account name?", allow_freeform=True)])

    answers = QuestionManager._validate_answers(request, {"account": "  Acme Corp  "})

    assert answers == {"account": "Acme Corp"}


def test_question_manager_requires_exact_option_id_match():
    request = SimpleNamespace(
        questions=[
            QuestionItem(
                id="choice",
                prompt="Pick one",
                options=[
                    QuestionOption(id="a", label="A"),
                    QuestionOption(id="b", label="B"),
                ],
            )
        ]
    )

    assert QuestionManager._validate_answers(request, {"choice": "a"}) == {"choice": "a"}
    with pytest.raises(ValueError, match="invalid selection"):
        QuestionManager._validate_answers(request, {"choice": " a "})
