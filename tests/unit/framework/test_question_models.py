from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from framework.models.question_models import QuestionItem, QuestionOption, QuestionResponse
from framework.services.question_manager import validate_question_answers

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

    answers = validate_question_answers(request.questions, {"account": "  Acme Corp  "})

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

    assert validate_question_answers(request.questions, {"choice": "a"}) == {"choice": "a"}
    with pytest.raises(ValueError, match="invalid selection"):
        validate_question_answers(request.questions, {"choice": " a "})


def test_question_manager_rejects_empty_answers():
    request = SimpleNamespace(questions=[QuestionItem(id="account", prompt="Account name?", allow_freeform=True)])

    with pytest.raises(ValueError, match="at least one question response"):
        validate_question_answers(request.questions, {})


@pytest.mark.parametrize(
    "payload",
    [
        {"answers": {}, "timed_out": False, "skipped": False},
        {"answers": {"q1": "a"}, "timed_out": True, "skipped": False},
        {"answers": {"q1": "a"}, "timed_out": False, "skipped": True},
        {"answers": {}, "timed_out": True, "skipped": True},
    ],
)
def test_question_response_rejects_contradictory_resolution_states(payload):
    with pytest.raises(ValidationError):
        QuestionResponse(request_id="request-1", responder="owner", **payload)
