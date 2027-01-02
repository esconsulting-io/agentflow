"""The REST and MCP boundaries share the same external request contract."""

from datetime import UTC, datetime

from pydantic import ValidationError
import pytest

from agentflow_core.decision_requests.models import AnswerDecision, CreateDecision

_REQUEST = {
    "title": "Which slot?",
    "source": "Calendar",
    "idempotency_key": "booking-1",
    "options": [{"id": "am", "label": "Morning"}, {"id": "pm", "label": "Afternoon"}],
}


def test_create_builds_one_freeform_choice_and_preserves_external_link() -> None:
    link = "https://example.org/time?q=1%202"
    request = CreateDecision.model_validate(
        {**_REQUEST, "link": link, "due_at": "2027-01-03T08:00:00+01:00", "recommended_option_id": "am"}
    )
    assert request.question().model_dump() == {
        "id": "choice",
        "prompt": "Which slot?",
        "options": _REQUEST["options"],
        "allow_freeform": True,
        "allow_multiple": False,
    }
    assert request.link == link
    assert request.due_at == datetime(2027, 1, 3, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "invalid",
    [
        {"title": " "},
        {"title": "x" * 201},
        {"context": "x" * 4001},
        {"source": "x" * 81},
        {"idempotency_key": " key "},
        {"options": [{"id": "a", "label": "A"}]},
        {"options": [{"id": str(i), "label": "A"} for i in range(7)]},
        {"options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}]},
        {"options": [{"id": "a", "label": "A"}, {"id": "b ", "label": "B"}]},
        {"options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B", "selected": True}]},
        {"recommended_option_id": "missing"},
        {"link": "javascript:alert(1)"},
        {"link": "https:///missing-host"},
        {"due_at": "2027-01-03T09:00:00"},
        {"due_at": "1234567890"},
        {"due_at": 1234567890},
        {"user_id": "another"},
        {"allow_freeform": False},
    ],
)
def test_rejects_ambiguous_or_unsafe_requests(invalid: dict) -> None:
    with pytest.raises(ValidationError):
        CreateDecision.model_validate({**_REQUEST, **invalid})


def test_only_an_empty_answer_map_can_skip() -> None:
    assert AnswerDecision.model_validate({}).answers == {}
    assert AnswerDecision.model_validate({"answers": {}}).answers == {}
    for invalid in (None, [], {"choice": ["x" * 4001]}, {"choice": 0}, {"choice": "\0"}):
        with pytest.raises(ValidationError):
            AnswerDecision.model_validate({"answers": invalid})
