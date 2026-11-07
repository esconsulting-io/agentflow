from unittest.mock import AsyncMock, patch

import pytest

from framework.llm.litellm_service import LiteLLMService

STRICT_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "reflection_result",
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
    service.enable_cost_tracking = False
    return service


@pytest.mark.parametrize("method_name", ["create_chat_completion", "create_response"])
@pytest.mark.parametrize("response_format", [{"type": "json_object"}, STRICT_RESPONSE_FORMAT])
async def test_response_format_constrains_tenant_model_fallback(method_name: str, response_format: dict) -> None:
    service = _service()
    resolve_model = AsyncMock(side_effect=RuntimeError("stop after policy resolution"))

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", resolve_model),
        pytest.raises(RuntimeError, match="stop after policy resolution"),
    ):
        await getattr(service, method_name)(
            messages=[{"role": "user", "content": "Judge this draft"}],
            model="openai/gpt-5.4-mini",
            temperature=0,
            stream=False,
            response_format=response_format,
            tenant_id="tenant-a",
        )

    resolve_model.assert_awaited_once_with(
        "tenant-a",
        "openai/gpt-5.4-mini",
        principal=None,
        allow_fallback=True,
        require_vision=False,
        require_tools=False,
        require_json_object=response_format["type"] == "json_object",
        require_json_schema=response_format["type"] == "json_schema",
    )


@pytest.fixture(autouse=True)
def _isolate_accounting_admission_for_provider_protocol(monkeypatch):
    monkeypatch.setattr("framework.llm.litellm_service.require_provider_execution_accounting", lambda **_kwargs: None)
