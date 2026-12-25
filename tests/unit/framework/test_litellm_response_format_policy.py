import pytest

from agentflow_core.llm.litellm_service import LiteLLMService

pytestmark = pytest.mark.usefixtures("isolate_accounting_admission_for_provider_protocol")

STRICT_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "judge_result",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"outcome": {"type": "string"}},
            "required": ["outcome"],
            "additionalProperties": False,
        },
    },
}


def _service() -> LiteLLMService:
    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.4-mini"
    service.request_timeout = 60
    return service


@pytest.mark.parametrize("method_name", ["create_chat_completion", "create_response"])
@pytest.mark.parametrize("response_format", [{"type": "json_object"}, STRICT_RESPONSE_FORMAT])
async def test_response_format_constrains_tenant_model_fallback(
    method_name: str, response_format: dict, fake_tenant_llm
) -> None:
    service = _service()
    fake_tenant_llm.model_error = RuntimeError("stop after policy resolution")

    with pytest.raises(RuntimeError, match="stop after policy resolution"):
        await getattr(service, method_name)(
            messages=[{"role": "user", "content": "Judge this draft"}],
            model="openai/gpt-5.4-mini",
            temperature=0,
            stream=False,
            response_format=response_format,
            tenant_id="tenant-a",
        )

    [call] = fake_tenant_llm.model_calls
    assert (call.tenant_id, call.model) == ("tenant-a", "openai/gpt-5.4-mini")
    expected = {
        "principal": None,
        "allow_fallback": True,
        "require_vision": False,
        "require_tools": False,
        "require_json_object": response_format["type"] == "json_object",
        "require_json_schema": response_format["type"] == "json_schema",
    }
    assert {key: call.kwargs[key] for key in expected} == expected
