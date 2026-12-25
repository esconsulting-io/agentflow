from decimal import Decimal
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.llm._prompt_cache import _openrouter_prompt_cache_key
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.model_registry import ModelSpec, ReasoningCapabilities
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.observability.usage_context import set_agent_name
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS


@pytest.fixture
async def send_chat(monkeypatch, fake_tenant_llm, recorded_admission):  # noqa: ARG001 - in-memory admission
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": requests[-1]["model"].removeprefix("openrouter/"),
                "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0},
            },
        )

    fake_tenant_llm.credentials = ResolvedLiteLLMCredentials(params={"api_key": "native-test-key"})
    monkeypatch.setattr("agentflow_core.request_capture.record_llm_request_snapshot", AsyncMock())
    monkeypatch.setattr("agentflow_core.llm.billing.usage_recording.record_llm_usage_event", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: client)
        monkeypatch.setattr(
            "agentflow_core.llm.providers.litellm_transport.shared_request_client", lambda **_kwargs: client
        )

        async def send(model, **params):
            requests.clear()
            output = await LiteLLMService().create_chat_completion(
                messages=[{"role": "user", "content": "hello"}],
                model=model,
                stream=False,
                _resolved_model=ResolvedTenantModel(
                    model=model, policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset())
                ),
                **params,
            )
            assert output.choices[0].message.content == "done"
            [wire] = requests
            return wire

        yield send


@pytest.mark.parametrize(
    ("reasoning_config", "include_reasoning", "expected_reasoning"),
    [
        (ReasoningConfig(), None, None),
        (ReasoningConfig(), False, {"exclude": True}),
        (ReasoningConfig(mode="enabled"), None, {"effort": "low"}),
        (ReasoningConfig(mode="enabled"), False, {"effort": "low", "exclude": True}),
        (ReasoningConfig(mode="disabled"), None, {"enabled": False}),
        (ReasoningConfig(mode="effort", effort="high"), None, {"effort": "high"}),
        (ReasoningConfig(mode="budget", reasoning_budget_tokens=4096), True, {"max_tokens": 4096, "exclude": False}),
    ],
)
async def test_openrouter_reasoning_is_encoded_once_at_provider_boundary(
    register_model_specs,
    send_chat,
    reasoning_config,
    include_reasoning,
    expected_reasoning,
):
    """The normal chat entry point sends exactly the requested reasoning settings on the wire."""
    model = "openrouter/test/reasoning-model"
    spec = ModelSpec(
        name="OpenRouter reasoning test model",
        context_window=128000,
        provider="openrouter",
        cost_per_1k_tokens={
            "input": Decimal("0.001"),
            "output": Decimal("0.002"),
            "cached": Decimal("0.0001"),
            "cache_write": Decimal("0.001"),
        },
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "high"),
            default_effort="low",
            supports_max_tokens=True,
            supports_enabled=True,
            supports_disabled=True,
        ),
        released_at="2026-08-23",
    )
    register_model_specs({model: spec})
    wire = await send_chat(model, max_tokens=10000, reasoning=reasoning_config, include_reasoning=include_reasoning)
    assert "reasoning_effort" not in wire
    if expected_reasoning is None:
        assert "reasoning" not in wire
    else:
        assert wire["reasoning"] == expected_reasoning


@pytest.mark.parametrize("conversation_id", ["conv-1", None])
async def test_openrouter_cache_affinity_reaches_wire(send_chat, conversation_id):
    model = "openrouter/openai/gpt-5.4"
    clear_context()
    try:
        set_agent_name("MainAgent")
        wire = await send_chat(
            model, tenant_id="tenant-a", context=ExecutionContext(call_id="c1", conversation_id=conversation_id)
        )
    finally:
        clear_context()
    key = _openrouter_prompt_cache_key(
        model=model, tenant_id="tenant-a", agent_name="MainAgent", conversation_id=conversation_id
    )
    field = "session_id" if conversation_id else "prompt_cache_key"
    assert wire[field] == key
    assert len(wire[field]) <= 256
    assert set(wire).intersection({"session_id", "prompt_cache_key", "prompt_cache_retention"}) == {field}


async def test_invalid_conversation_id_is_rejected_before_openrouter_dispatch(send_chat, monkeypatch):
    dispatch = AsyncMock()
    monkeypatch.setattr("agentflow_core.llm.providers.openrouter.OpenRouterChatAdapter.complete", dispatch)
    with pytest.raises(ValueError, match="conversation_id must be"):
        await send_chat("openrouter/openai/gpt-5.4", context=ExecutionContext(call_id="c1", conversation_id=""))
    dispatch.assert_not_awaited()
