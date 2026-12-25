"""Canonical reasoning choices reach native Anthropic HTTP requests unchanged."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import get_model_spec, get_supported_model_ids
from agentflow_core.llm.reasoning import REASONING_BUDGET_TOKENS, ReasoningConfig
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS

BUDGET_MODELS = [
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
]
ADAPTIVE_MODELS = [
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-5",
    "anthropic/claude-fable-5",
    "anthropic/claude-mythos-5",
    "anthropic/claude-fable-5-1",
    "anthropic/claude-fable-5-2",
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
    "anthropic/claude-haiku-5-5",
]


@pytest.fixture
async def wire_call(monkeypatch, fake_tenant_llm):
    captured = []

    async def transport(request):
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_native",
                "model": body["model"],
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: client)
        legacy_handler = Mock(side_effect=AssertionError("Native Anthropic initialized a LiteLLM HTTP handler"))
        monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.shared_request_client", legacy_handler)
        fake_tenant_llm.credentials = ResolvedLiteLLMCredentials(params={"api_key": "native-test-key"})
        monkeypatch.setattr("agentflow_core.request_capture.record_llm_request_snapshot", AsyncMock())
        legacy = AsyncMock(side_effect=AssertionError("Native Anthropic entrypoint reached LiteLLM transport"))
        monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.acompletion", legacy)
        monkeypatch.setattr(
            "agentflow_core.llm.billing.usage_recording.record_llm_usage_event", AsyncMock(return_value=True)
        )
        service = LiteLLMService()

        async def call(model, **kwargs):
            captured.clear()
            output = await service.create_chat_completion(
                model=model,
                messages=[{"role": "user", "content": "hello"}],
                stream=False,
                _resolved_model=ResolvedTenantModel(
                    model=model, policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset())
                ),
                **kwargs,
            )
            assert output.choices[0].message.content == "done"
            legacy.assert_not_awaited()
            legacy_handler.assert_not_called()
            assert len(captured) == 1
            return captured[0]

        yield call


@pytest.mark.parametrize("model", BUDGET_MODELS)
@pytest.mark.parametrize("effort", ["low", "high", "xhigh", "max"])
async def test_budgeted_thinking_reaches_native_wire_without_sampling(wire_call, model, effort):
    body = await wire_call(model, temperature=0.7, top_p=0.9, reasoning=ReasoningConfig.from_effort(effort))
    assert body["thinking"] == {"type": "enabled", "budget_tokens": REASONING_BUDGET_TOKENS[effort]}
    assert body["max_tokens"] == get_model_spec(model).max_tokens
    assert "temperature" not in body
    assert "top_p" not in body


@pytest.mark.parametrize("model", ADAPTIVE_MODELS)
async def test_adaptive_thinking_reaches_native_wire_without_legacy_budget(wire_call, model):
    body = await wire_call(model, temperature=0.7, reasoning=ReasoningConfig.from_effort("low"))
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "low"}
    assert "reasoning_effort" not in body
    assert "temperature" not in body


async def test_all_thinking_history_reaches_native_complete_wire(wire_call):
    body = await wire_call(ADAPTIVE_MODELS[0], thinking_history="all")
    assert body["context_management"] == {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}


@pytest.mark.parametrize(
    "model", ["openai/gpt-5.4", "bedrock/anthropic.claude-sonnet-4-6", "openrouter/anthropic/claude-sonnet-4.6"]
)
async def test_thinking_history_rejects_other_provider_routes_before_http(wire_call, model):
    with pytest.raises(ValueError, match="thinking_history.*unsupported"):
        await wire_call(model, thinking_history=2)


@pytest.mark.parametrize("model", [BUDGET_MODELS[0], ADAPTIVE_MODELS[1]])
@pytest.mark.parametrize("show_reasoning", [False, True])
async def test_thinking_visibility_does_not_change_reasoning(wire_call, model, show_reasoning):
    body = await wire_call(model, reasoning=ReasoningConfig.from_effort("low"), show_reasoning=show_reasoning)
    assert body["thinking"]["display"] == ("summarized" if show_reasoning else "omitted")
    if model == BUDGET_MODELS[0]:
        assert body["thinking"]["budget_tokens"] == 1024
    else:
        assert body["output_config"]["effort"] == "low"


@pytest.mark.parametrize("model", [BUDGET_MODELS[0], ADAPTIVE_MODELS[1]])
async def test_reasoning_omission_and_disable_are_distinct(wire_call, model):
    omitted = await wire_call(model)
    assert "thinking" not in omitted
    disabled = await wire_call(model, reasoning=ReasoningConfig.from_effort("none"))
    assert disabled["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize("effort", ["low", "xhigh", "max"])
async def test_budget_that_cannot_fit_is_rejected_before_native_dispatch(wire_call, effort):
    with pytest.raises(ValueError, match="must exceed reasoning budget"):
        await wire_call(
            BUDGET_MODELS[0], reasoning=ReasoningConfig.from_effort(effort), max_tokens=REASONING_BUDGET_TOKENS[effort]
        )


def test_default_output_limit_fits_every_budget_thinking_effort():
    """Default agent output limits must fit every advertised native thinking budget."""
    config = MemoryConfig()
    unfit = {
        model_id: (effort, config.output_token_limit_for(model_id, None))
        for model_id in get_supported_model_ids()
        for spec in [get_model_spec(model_id)]
        if spec is not None and spec.thinking_mechanism == "budget"
        for effort in spec.reasoning.supported_efforts
        if effort in REASONING_BUDGET_TOKENS
        and config.output_token_limit_for(model_id, None) <= REASONING_BUDGET_TOKENS[effort]
    }
    assert unfit == {}
