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


@pytest.mark.parametrize("model", [BaseAgentRequest, AgentRequestOptions])
def test_request_contracts_reject_non_strict_response_format(model: type) -> None:
    kwargs = {"response_format": {"type": "json_object"}}
    if model is BaseAgentRequest:
        kwargs.update({"message": "Return an answer.", "message_id": "message-1"})

    with pytest.raises(ValidationError, match="exactly 'type' and 'json_schema'"):
        model(**kwargs)


def test_runtime_overrides_reject_structured_output_for_unsupported_model(monkeypatch) -> None:
    monkeypatch.setattr(shared, "supports_json_schema_response_format", lambda _model: False)

    with pytest.raises(ValidationError, match="does not support strict JSON Schema"):
        AgentRuntimeOverrides(
            model="openai/gpt-5.4",
            response_format=_response_format(),
        )
