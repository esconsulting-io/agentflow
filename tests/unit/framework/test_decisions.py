"""Native answers remain typed and cannot silently turn failures into routing values."""

from pydantic import ValidationError
import pytest

from framework.decisions.models import DecisionRequest, validate_answers

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def request():
    return DecisionRequest(
        items=[{"id": "item", "state": "request"}],
        questions={
            "research": {"type": "noul", "instructions": "Needs research?"},
            "team": {
                "type": "choice",
                "instructions": "Which team?",
                "criteria": {"sales": "Sales", "support": "Support"},
            },
            "priority": {"type": "score", "instructions": "Urgency?", "criteria": ["Low", "High"]},
        },
    )


def answers():
    return {
        "research": {"type": "noul", "noul": 0.8},
        "team": {"type": "choice", "choice": "support", "probabilities": {"sales": 0.1, "support": 0.9}},
        "priority": {
            "type": "score",
            "legend": {"0": "Low", "1": "High"},
            "score": 0.7,
            "probabilities": {"0": 0.3, "1": 0.7},
        },
    }


def test_native_values_are_not_replaced_by_confidence_or_booleans():
    result = validate_answers(answers(), request().questions)
    assert result["research"].noul == 0.8
    assert result["team"].choice == "support"
    assert result["team"].probabilities == {"sales": 0.1, "support": 0.9}
    assert result["priority"].score == 0.7


@pytest.mark.parametrize("field,value", [("noul", True), ("noul", 1.1), ("noul", float("nan"))])
def test_invalid_probability_never_becomes_a_decision(field, value):
    payload = answers()
    payload["research"][field] = value
    with pytest.raises(ValidationError):
        validate_answers(payload, request().questions)


def test_missing_question_unknown_choice_and_broken_distribution_are_rejected():
    payload = answers()
    payload.pop("research")
    with pytest.raises(ValueError, match="exactly"):
        validate_answers(payload, request().questions)
    payload = answers()
    payload["team"]["choice"] = "other"
    with pytest.raises(ValueError, match="options"):
        validate_answers(payload, request().questions)
    payload = answers()
    payload["priority"]["probabilities"]["1"] = 0.1
    with pytest.raises(ValueError, match="sum"):
        validate_answers(payload, request().questions)


def test_refusal_is_preserved_and_duplicate_item_identity_is_refused():
    payload = answers()
    payload["research"] = {"type": "refusal"}
    assert validate_answers(payload, request().questions)["research"].type == "refusal"
    with pytest.raises(ValueError, match="unique"):
        DecisionRequest(
            items=[{"id": "same", "state": "a"}, {"id": "same", "state": "b"}], questions=request().questions
        )


def test_response_contract_requires_the_serialized_fields_consumers_validate():
    from fastapi import FastAPI

    from app.endpoints.llm_decisions import router
    from framework.decisions.models import DecisionResponse, DecisionResult

    app = FastAPI()
    app.include_router(router)
    schemas = app.openapi()["components"]["schemas"]
    result = DecisionResult(id="item", status="cancelled")
    response = DecisionResponse(
        id="operation",
        status="cancelled",
        model=None,
        questions={},
        results=[result],
        progress={
            "total": 1,
            "pending": 0,
            "processing": 0,
            "succeeded": 0,
            "failed": 0,
            "refused": 0,
            "submission_unknown": 0,
            "cancelled": 1,
            "items": [{"id": "item", "status": "cancelled"}],
        },
    )
    assert set(schemas["DecisionResult"]["required"]) == set(result.model_dump(mode="json"))
    assert set(schemas["DecisionResponse"]["required"]) == set(response.model_dump(mode="json"))
