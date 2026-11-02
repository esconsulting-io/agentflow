"""Agent Chat coverage for ``top_p`` forwarding at the provider boundary.

``top_p`` is dropped for a model whose effective (tenant-remapped) identity
does not support it, and carried through untouched for one that does. Both
assertions are about the request Agent Chat hands the provider, not about the
context budget that sizes it — see ``test_agent_chat_context_budget.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import litellm as real_litellm
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.llm.litellm_service import LiteLLMService, _BudgetReservationBundle
from framework.llm.model_registry import ReasoningConfig
from framework.models.executable import ExecutionContext
from framework.services.tenant_llm_service import (
    ResolvedLiteLLMCredentials,
    ResolvedTenantModel,
    TenantModelPolicy,
)

pytestmark = [pytest.mark.component, pytest.mark.regression]


@pytest.mark.asyncio
async def test_agent_chat_omits_top_p_for_remapped_effective_model(admitted_budget_context) -> None:
    """Agent Chat must validate the effective model at the provider boundary."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="TopPBoundaryAgent",
        llm_service=service,
        llm_config={"model": "anthropic/claude-sonnet-4-6", "temperature": 1.0},
        enable_reflection=False,
        max_turns=1,
    )
    resolved_model = ResolvedTenantModel(
        model="anthropic/claude-opus-4-8",
        policy=TenantModelPolicy("platform", frozenset(), frozenset()),
    )

    async def _provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                )
            ],
            model=resolved_model.model,
        )

    with (
        patch.object(service, "create_response", wraps=service.create_response) as agent_request,
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **params: params),
        patch(
            "framework.llm.litellm_service._resolve_cached_litellm_credentials",
            new=AsyncMock(return_value=ResolvedLiteLLMCredentials()),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.exceptions = real_litellm.exceptions
        mock_litellm.get_supported_openai_params.return_value = ["temperature", "max_tokens", "stream"]
        mock_litellm.acompletion = AsyncMock(return_value=_provider_stream())

        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "hi"}],
            context=ExecutionContext(call_id="call_1", root_call_id="call_1"),
            params=LLMCallOverrides(top_p=0.8),
            resolved_tenant_model=resolved_model,
        ):
            pass

    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["model"] == "anthropic/claude-sonnet-4-6"
    assert request_kwargs["top_p"] == 0.8
    assert request_kwargs["_resolved_model"] is resolved_model

    provider_kwargs = mock_litellm.acompletion.await_args.kwargs
    assert provider_kwargs["model"] == resolved_model.model
    assert "top_p" not in provider_kwargs


@pytest.mark.asyncio
async def test_agent_chat_forwards_top_p_for_an_affected_openai_responses_model() -> None:
    """Agent Chat must carry an explicit override into the Responses request path."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="OpenAITopPBoundaryAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.5", "temperature": 1.0},
        enable_reflection=False,
        max_turns=1,
    )
    resolved_model = ResolvedTenantModel(
        model="openai/gpt-5.5",
        policy=TenantModelPolicy("platform", frozenset(), frozenset()),
    )

    async def provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                )
            ],
            model=resolved_model.model,
        )

    with patch.object(service, "create_response", new=AsyncMock(return_value=provider_stream())) as agent_request:
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "hi"}],
            context=ExecutionContext(call_id="call_openai", root_call_id="call_openai"),
            params=LLMCallOverrides(top_p=0.8),
            resolved_tenant_model=resolved_model,
            system_messages=[],
        ):
            pass

    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["model"] == "openai/gpt-5.5"
    assert request_kwargs["top_p"] == 0.8
    assert request_kwargs["_resolved_model"] is resolved_model


@pytest.mark.asyncio
async def test_agent_chat_forwards_show_reasoning_to_provider_request() -> None:
    """The persisted showReasoning preference must reach the provider boundary unchanged."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="AnthropicReasoningDisplayAgent",
        llm_service=service,
        llm_config={"model": "anthropic/claude-opus-4-8", "temperature": 1.0},
        enable_reflection=False,
        max_turns=1,
    )

    async def provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                )
            ],
            model="anthropic/claude-opus-4-8",
        )

    with patch.object(service, "create_response", new=AsyncMock(return_value=provider_stream())) as agent_request:
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "hi"}],
            context=ExecutionContext(call_id="call_reasoning_display", root_call_id="call_reasoning_display"),
            params=LLMCallOverrides(reasoning=ReasoningConfig(mode="effort", effort="high"), show_reasoning=False),
            resolved_tenant_model=ResolvedTenantModel(
                model="anthropic/claude-opus-4-8",
                policy=TenantModelPolicy("platform", frozenset(), frozenset()),
            ),
            system_messages=[],
        ):
            pass

    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["reasoning"] == ReasoningConfig(mode="effort", effort="high")
    assert request_kwargs["show_reasoning"] is False
