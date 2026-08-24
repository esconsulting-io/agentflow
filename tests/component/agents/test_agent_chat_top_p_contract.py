"""Agent Chat coverage for effective-model capability enforcement."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import litellm as real_litellm
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.conversation_memory import ChainedContextCompactionUnsupported
from framework.llm.litellm_service import (
    LiteLLMService,
    _BudgetReservationBundle,
    _GovernedCredentials,
)
from framework.models.executable import ExecutionContext
from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

pytestmark = [pytest.mark.component, pytest.mark.regression]


@pytest.mark.asyncio
async def test_agent_chat_omits_top_p_for_remapped_effective_model() -> None:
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

    governed_credentials = _GovernedCredentials(
        credentials=SimpleNamespace(params={}),
        budget_reservations=_BudgetReservationBundle(),
    )
    with (
        patch.object(service, "create_response", wraps=service.create_response) as agent_request,
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **params: params),
        patch(
            "framework.llm.litellm_service._resolve_litellm_credentials_with_governance",
            new=AsyncMock(return_value=governed_credentials),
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
async def test_agent_chat_rechecks_assembled_request_and_retries_once_after_compaction() -> None:
    """The final guard must include provider-boundary content absent at turn-start."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="ContextBudgetAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 1.0, "max_tokens": 20},
        enable_reflection=False,
        max_turns=1,
    )

    async def provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            model="openai/gpt-5.4",
        )

    recovered_history = [{"role": "user", "content": "short"}]
    recovery = AsyncMock(return_value=recovered_history)
    agent.memory_manager.reactive_recovery = recovery
    with (
        patch("framework.agents.conversation_memory.get_model_context_window", return_value=100),
        patch.object(agent.memory_manager, "count_outbound_context_tokens", new=AsyncMock(side_effect=[90, 10])),
        patch.object(service, "create_response", new=AsyncMock(return_value=provider_stream())) as request,
    ):
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "long"}],
            context=ExecutionContext(call_id="context_budget", root_call_id="context_budget"),
            params=LLMCallOverrides(model="openai/gpt-5.4", max_tokens=20),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Look up a value",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        ):
            pass

    recovery.assert_awaited_once()
    request.assert_awaited_once()
    request_messages = request.await_args.kwargs["messages"]
    assert any(message.get("content") == "short" for message in request_messages)
    assert any(message.get("content") == "assembled instructions" for message in request_messages)


@pytest.mark.asyncio
async def test_xai_chained_request_does_not_locally_compact_provider_owned_history() -> None:
    """A chained xAI request must fail closed instead of compacting dead local state."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="ChainedContextBudgetAgent",
        llm_service=service,
        llm_config={"model": "xai/grok-4", "temperature": 1.0, "max_tokens": 20},
        enable_reflection=False,
        max_turns=1,
    )
    context = ExecutionContext(call_id="xai_context_budget", root_call_id="xai_context_budget")
    context.add_custom_metric("last_response_id", "resp_xai")
    context.add_custom_metric("last_response_provider", "xai")
    context.add_custom_metric("last_response_model", "xai/grok-4")
    recovery = AsyncMock()
    agent.memory_manager.reactive_recovery = recovery

    with (
        patch("framework.agents.conversation_memory.get_model_context_window", return_value=100),
        patch.object(agent.memory_manager, "count_outbound_context_tokens", new=AsyncMock(return_value=90)),
        patch.object(service, "create_response", new=AsyncMock()) as request,
        pytest.raises(ChainedContextCompactionUnsupported, match="cannot measure or locally compact"),
    ):
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "pending"}],
            context=context,
            params=LLMCallOverrides(model="xai/grok-4", max_tokens=20),
            system_messages=[],
        ):
            pass

    recovery.assert_not_awaited()
    request.assert_not_awaited()
