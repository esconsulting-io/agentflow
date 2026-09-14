from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints import shared
from app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from framework.agent_request_options import AgentRequestOptions
from framework.llm.response_formats import strict_json_schema
from framework.utils.kwargs_utils import build_execution_kwargs

pytestmark = pytest.mark.unit


def _response_format() -> dict:
    return strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})


def test_chat_request_validates_and_forwards_response_format() -> None:
    response_format = _response_format()
    request = BaseAgentRequest(
        message="Return an answer.",
        message_id="message-1",
        response_format=response_format,
    )

    assert build_execution_kwargs(request)["response_format"] == response_format


def test_workflow_request_emits_response_format_alias() -> None:
    response_format = _response_format()
    options = AgentRequestOptions(responseFormat=response_format)

    assert options.to_workflow_api_payload()["responseFormat"] == response_format


def test_request_schema_exposes_discriminated_response_format_contract() -> None:
    schema = BaseAgentRequest.model_json_schema()
    response_format = schema["properties"]["response_format"]["anyOf"][0]

    assert response_format == {
        "discriminator": {
            "mapping": {
                "json_object": "#/$defs/JsonObjectResponseFormat",
                "json_schema": "#/$defs/JsonSchemaResponseFormat",
            },
            "propertyName": "type",
        },
        "oneOf": [
            {"$ref": "#/$defs/JsonObjectResponseFormat"},
            {"$ref": "#/$defs/JsonSchemaResponseFormat"},
        ],
    }
    assert schema["$defs"]["JsonObjectResponseFormat"]["additionalProperties"] is False
    assert schema["$defs"]["JsonSchemaResponseFormat"]["additionalProperties"] is False
    assert schema["$defs"]["StrictJsonSchemaDefinition"]["properties"]["strict"]["const"] is True


def test_workflow_request_emits_all_agent_runtime_overrides() -> None:
    memory_policy = {
        "archival_auto_recall": True,
        "conversation_auto_recall": False,
        "min_score": 0.4,
        "archival_limit": 12,
        "conversation_limit": 2,
        "conversation_max_chars": 4200,
        "include_user_core": True,
        "include_agent_core": False,
    }
    options = AgentRequestOptions(
        model="openai/gpt-5.4",
        temperature=0.7,
        maxTokens=4096,
        topP=0.8,
        frequencyPenalty=0.2,
        presencePenalty=-0.1,
        enableReflection=True,
        reasoningEffort="high",
        memoryPolicy=memory_policy,
        voice="friendly",
        style="step-by-step",
        verbosity="high",
    )

    assert options.to_workflow_api_payload() == {
        "model": "openai/gpt-5.4",
        "temperature": 0.7,
        "maxTokens": 4096,
        "topP": 0.8,
        "frequencyPenalty": 0.2,
        "presencePenalty": -0.1,
        "enableReflection": True,
        "reasoningEffort": "high",
        "memoryPolicy": memory_policy,
        "voice": "friendly",
        "style": "step-by-step",
        "verbosity": "high",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("topP", 1.1),
        ("frequencyPenalty", -2.1),
        ("presencePenalty", 2.1),
    ],
)
def test_workflow_request_rejects_invalid_sampling_overrides(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        AgentRequestOptions(**{field: value})


@pytest.mark.parametrize("model", [BaseAgentRequest, AgentRequestOptions])
def test_request_contracts_accept_json_object_response_format(model: type) -> None:
    kwargs = {"response_format": {"type": "json_object"}}
    if model is BaseAgentRequest:
        kwargs.update({"message": "Return an answer.", "message_id": "message-1"})

    request = model(**kwargs)

    assert request.response_format == {"type": "json_object"}


def test_runtime_overrides_allow_json_object_for_model_without_json_schema_support(monkeypatch) -> None:
    monkeypatch.setattr(shared, "supports_json_schema_response_format", lambda _model: False)

    overrides = AgentRuntimeOverrides(
        model="openai/gpt-5.4",
        response_format={"type": "json_object"},
    )

    assert overrides.response_format == {"type": "json_object"}


def test_runtime_overrides_reject_structured_output_for_unsupported_model(monkeypatch) -> None:
    monkeypatch.setattr(shared, "supports_json_schema_response_format", lambda _model: False)

    with pytest.raises(ValidationError, match="does not support strict JSON Schema"):
        AgentRuntimeOverrides(
            model="openai/gpt-5.4",
            response_format=_response_format(),
        )


@pytest.mark.parametrize("turns", [30, 100])
def test_workflow_turn_budget_accepts_and_forwards_raised_limits(turns: int) -> None:
    assert AgentRequestOptions(maxTurns=turns).to_workflow_api_payload()["maxTurns"] == turns


@pytest.mark.parametrize("turns", [0, 101, "30", True])
def test_workflow_turn_budget_rejects_out_of_bounds_or_non_integer_values(turns) -> None:
    with pytest.raises(ValidationError):
        AgentRequestOptions(maxTurns=turns)
