from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from agentflow_core.llm import model_registry
from agentflow_core.model_requests.response_formats import strict_json_schema
from agentflow_core.utils.kwargs_utils import build_execution_kwargs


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


def test_request_contract_accepts_json_object_response_format() -> None:
    request = BaseAgentRequest(
        message="Return an answer.", message_id="message-1", response_format={"type": "json_object"}
    )

    assert request.response_format == {"type": "json_object"}


def test_runtime_overrides_allow_json_object_for_model_without_json_schema_support(monkeypatch) -> None:
    monkeypatch.setattr(model_registry, "supports_json_schema_response_format", lambda _model: False)

    overrides = AgentRuntimeOverrides(
        model="openai/gpt-5.4",
        response_format={"type": "json_object"},
    )

    assert overrides.response_format == {"type": "json_object"}


@pytest.mark.parametrize(
    "model",
    ["anthropic/claude-sonnet-4-6", "bedrock/anthropic.claude-sonnet-5-5"],
)
def test_runtime_overrides_reject_json_object_for_unsupported_model(model: str) -> None:
    with pytest.raises(ValidationError, match="does not support JSON object"):
        AgentRuntimeOverrides(model=model, response_format={"type": "json_object"})


def test_runtime_overrides_reject_structured_output_for_unsupported_model(monkeypatch) -> None:
    monkeypatch.setattr(model_registry, "supports_json_schema_response_format", lambda _model: False)

    with pytest.raises(ValidationError, match="does not support strict JSON Schema"):
        AgentRuntimeOverrides(
            model="openai/gpt-5.4",
            response_format=_response_format(),
        )


@pytest.mark.parametrize(
    "options",
    [
        {"structured_preview": True},
        {"structured_preview": True, "stream": False, "response_format": {"type": "json_object"}},
        {"structured_preview": "false", "response_format": {"type": "json_object"}},
    ],
)
def test_preview_rejects_unstructured_buffered_or_ambiguous_requests(options: dict) -> None:
    with pytest.raises(ValidationError, match="structured_preview"):
        BaseAgentRequest(message="Return JSON", message_id="message-1", **options)
