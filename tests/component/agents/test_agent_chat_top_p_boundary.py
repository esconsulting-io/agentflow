"""Agent Chat coverage for ``top_p`` forwarding at the provider boundary.

``top_p`` is dropped for a model whose effective (tenant-remapped) identity
does not support it, and carried through untouched for one that does. Both
assertions are about the request Agent Chat hands the provider, not about the
context budget that sizes it — see ``test_agent_chat_context_budget.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import litellm as real_litellm
import pytest

from config.settings import DEFAULT_AGENT_MAX_TOKENS
from framework.agents import agent as agent_module
from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.conversation_memory import (
    ChainedContextCompactionUnsupported,
    ConversationMemoryManager,
    MemoryConfig,
    OutboundContextBudgetExceeded,
)
from framework.agents.message_seq import SEQ_KEY
from framework.llm.litellm_service import (
    LiteLLMService,
    _BudgetReservationBundle,
)
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.services.tenant_llm_service import (
    ResolvedLiteLLMCredentials,
    ResolvedTenantModel,
    TenantModelPolicy,
)

pytestmark = [pytest.mark.component, pytest.mark.regression]


@pytest.mark.asyncio
async def test_outbound_context_budget_counts_provider_visible_reasoning() -> None:
    """The final guard must include reasoning payloads LiteLLM otherwise ignores."""
    manager = ConversationMemoryManager()
    plain = [{"role": "assistant", "content": "answer"}]
    anthropic = [
        {
            "role": "assistant",
            "content": "answer",
            "thinking_blocks": [{"type": "thinking", "thinking": "think " * 2_000, "signature": "signed"}],
        }
    ]
    openai = [
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_items": {
                "model": "openai/gpt-5.4",
                "items": [{"encrypted_content": "encrypted " * 2_000}],
            },
        }
    ]
    deepseek = [
        {
            "role": "assistant",
            "content": "I will look that up.",
            "reasoning_content": "think " * 2_000,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
        }
    ]

    plain_tokens = await manager.count_outbound_context_tokens(
        plain,
        tools=None,
        model="anthropic/claude-sonnet-4-5-20250929",
    )
    anthropic_tokens = await manager.count_outbound_context_tokens(
        anthropic,
        tools=None,
        model="anthropic/claude-sonnet-4-5-20250929",
    )
    openai_tokens = await manager.count_outbound_context_tokens(openai, tools=None, model="openai/gpt-5.4")
    deepseek_plain_tokens = await manager.count_outbound_context_tokens(
        plain,
        tools=None,
        model="openrouter/deepseek/deepseek-v4-pro",
    )
    deepseek_tokens = await manager.count_outbound_context_tokens(
        deepseek,
        tools=None,
        model="openrouter/deepseek/deepseek-v4-pro",
    )

    assert anthropic_tokens > plain_tokens
    assert openai_tokens > plain_tokens
    assert deepseek_tokens > deepseek_plain_tokens


@pytest.mark.asyncio
async def test_outbound_context_budget_prices_reasoning_exactly_once() -> None:
    """The counted copy must price the provider-visible payload, never double it."""
    manager = ConversationMemoryManager()
    anthropic_model = "anthropic/claude-sonnet-4-5-20250929"
    deepseek_model = "openrouter/deepseek/deepseek-v4-pro"
    reasoning = "think " * 2_000

    # Rebuilt Anthropic assistant turns carry BOTH the raw string and the
    # blocks for the same reasoning; dispatch sends only the blocks.
    blocks_only = [
        {
            "role": "assistant",
            "content": "answer",
            "thinking_blocks": [{"type": "thinking", "thinking": reasoning, "signature": "signed"}],
        }
    ]
    blocks_and_raw_field = [dict(blocks_only[0], reasoning_content=reasoning)]

    plain = [{"role": "assistant", "content": "answer"}]
    plain_with_raw_field = [dict(plain[0], reasoning_content=reasoning)]

    tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    deepseek_tool_turn = [
        {
            "role": "assistant",
            "content": "I will look that up.",
            "reasoning_content": reasoning,
            "tool_calls": tool_calls,
        }
    ]
    # The same payload DeepSeek actually receives: reasoning replayed once.
    deepseek_dispatched_shape = [
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "I will look that up."}, {"type": "text", "text": reasoning}],
            "tool_calls": tool_calls,
        }
    ]
    deepseek_without_reasoning = [{"role": "assistant", "content": "I will look that up.", "tool_calls": tool_calls}]

    blocks_only_tokens = await manager.count_outbound_context_tokens(blocks_only, tools=None, model=anthropic_model)
    blocks_and_raw_field_tokens = await manager.count_outbound_context_tokens(
        blocks_and_raw_field, tools=None, model=anthropic_model
    )
    plain_tokens = await manager.count_outbound_context_tokens(plain, tools=None, model=anthropic_model)
    plain_with_raw_field_tokens = await manager.count_outbound_context_tokens(
        plain_with_raw_field, tools=None, model=anthropic_model
    )
    deepseek_tokens = await manager.count_outbound_context_tokens(deepseek_tool_turn, tools=None, model=deepseek_model)
    deepseek_dispatched_tokens = await manager.count_outbound_context_tokens(
        deepseek_dispatched_shape, tools=None, model=deepseek_model
    )
    deepseek_without_reasoning_tokens = await manager.count_outbound_context_tokens(
        deepseek_without_reasoning, tools=None, model=deepseek_model
    )

    # Anthropic: the raw field is stripped at dispatch, so it must not be priced.
    assert blocks_and_raw_field_tokens == blocks_only_tokens
    # Any non-DeepSeek turn: the raw field never reaches the provider.
    assert plain_with_raw_field_tokens == plain_tokens
    # DeepSeek tool turns keep their CoT on the wire — priced exactly once.
    assert deepseek_tokens > deepseek_without_reasoning_tokens
    assert deepseek_tokens == deepseek_dispatched_tokens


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


class _FakeSummarizerService:
    """Minimal summarizer stand-in for the real checkpointed compaction path."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def create_chat_completion(self, *, messages, **_kwargs):
        self.prompts.append(messages[0]["content"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _guard_agent(service: LiteLLMService, name: str) -> Agent:
    return Agent(
        name=name,
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 1.0, "max_tokens": 20},
        enable_reflection=False,
        max_turns=1,
    )


def _guard_provider_stream():
    async def _stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            model="openai/gpt-5.4",
        )

    return _stream()


def _seeded_history() -> list[dict[str, Any]]:
    """Persistable history: every message carries a real DB part seq."""
    return [{"role": "user", "content": f"turn {index}", SEQ_KEY: index} for index in range(1, 9)]


def _install_checkpoint_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """Back ``ConversationService`` checkpoint I/O with an in-memory store."""
    store: dict[str, dict[str, Any]] = {}

    async def _get_checkpoint(conversation_id: str, **_kwargs):
        return store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict[str, Any], expected_updated_at, **_kwargs):
        store[conversation_id] = checkpoint
        return True

    async def _add_system_event_part(**_kwargs):
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add_system_event_part))
    return store


@pytest.mark.asyncio
async def test_context_guard_compacts_through_the_checkpointed_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard is the steady-state compactor, so it must persist a checkpoint.

    Reactive recovery skips all checkpoint I/O by construction, so a durable
    checkpoint write is the assertion that distinguishes the two modes for
    real — not just the shape of the call the guard makes.
    """
    store = _install_checkpoint_store(monkeypatch)
    service = LiteLLMService(enable_cost_tracking=False)
    agent = _guard_agent(service, "CheckpointedGuardAgent")
    agent.memory_manager = ConversationMemoryManager(
        MemoryConfig(keep_messages=2),
        llm_service=_FakeSummarizerService(),
    )

    manage_kwargs: list[dict[str, Any]] = []
    real_manage = agent.memory_manager.manage_conversation_history

    async def _recording_manage(history, **kwargs):
        manage_kwargs.append(kwargs)
        return await real_manage(history, **kwargs)

    context = ExecutionContext(call_id="guard_checkpoint", root_call_id="guard_checkpoint")
    context.conversation_id = "conv_guard_checkpoint"
    context.conversation_history = _seeded_history()

    recovery = AsyncMock()
    agent.memory_manager.reactive_recovery = recovery
    with (
        patch.object(agent.memory_manager, "manage_conversation_history", new=_recording_manage),
        patch.object(
            agent.memory_manager,
            "count_outbound_context_tokens",
            new=AsyncMock(side_effect=[10_000_000, 10]),
        ),
        patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request,
    ):
        async for _event, _payload in agent.chat(
            messages=list(context.conversation_history),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4", max_tokens=20),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            pass

    # (a) the checkpointed manage path ran with the trigger bypass, not recovery
    recovery.assert_not_awaited()
    assert len(manage_kwargs) == 1
    assert manage_kwargs[0]["summarize_even_if_under_limit"] is True
    assert manage_kwargs[0]["persist_checkpoint"] is True
    assert manage_kwargs[0]["active_model"] == "openai/gpt-5.4"
    assert manage_kwargs[0]["conversation_id"] == "conv_guard_checkpoint"
    # (b) the checkpoint actually persisted, so the next turn takes the fast path
    assert store["conv_guard_checkpoint"]["summary_text"] == "summary-1"
    # the compacted history really reached the provider
    request.assert_awaited_once()
    request_messages = request.await_args.kwargs["messages"]
    assert any(message.get("content") == "assembled instructions" for message in request_messages)


@pytest.mark.asyncio
async def test_context_guard_raises_when_compaction_cannot_fit_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request still over budget after checkpointed compaction is terminal."""
    _install_checkpoint_store(monkeypatch)
    service = LiteLLMService(enable_cost_tracking=False)
    agent = _guard_agent(service, "TerminalGuardAgent")
    agent.memory_manager = ConversationMemoryManager(
        MemoryConfig(keep_messages=2),
        llm_service=_FakeSummarizerService(),
    )

    context = ExecutionContext(call_id="guard_terminal", root_call_id="guard_terminal")
    context.conversation_id = "conv_guard_terminal"
    context.conversation_history = _seeded_history()

    with (
        patch.object(
            agent.memory_manager,
            "count_outbound_context_tokens",
            new=AsyncMock(side_effect=[10_000_000, 9_000_000]),
        ),
        patch.object(service, "create_response", new=AsyncMock()) as request,
        pytest.raises(OutboundContextBudgetExceeded, match="exceeds the"),
    ):
        async for _event, _payload in agent.chat(
            messages=list(context.conversation_history),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4", max_tokens=20),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            pass

    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_context_guard_clamps_output_reserve_for_an_unknown_context_window() -> None:
    """An unregistered window must still leave a positive input budget."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="UnknownWindowGuardAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 1.0},
        enable_reflection=False,
        max_turns=1,
    )
    recovery = AsyncMock()
    manage = AsyncMock()
    agent.memory_manager.reactive_recovery = recovery
    agent.memory_manager.manage_conversation_history = manage

    with (
        patch("framework.agents.conversation_memory.get_model_context_window", return_value=None),
        patch.object(agent_module.logger, "warning") as log_warning,
        patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request,
    ):
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "a short question"}],
            context=ExecutionContext(call_id="unknown_window", root_call_id="unknown_window"),
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            pass

    # 16_000-token fallback window -> 14_400 policy limit; the 16_384 default
    # reserve would make the budget negative and fail every single call.
    request.assert_awaited_once()
    recovery.assert_not_awaited()
    manage.assert_not_awaited()

    clamp_calls = [
        call
        for call in log_warning.call_args_list
        if call.kwargs.get("event") == "agent.context_guard_output_reserve_clamped"
    ]
    assert len(clamp_calls) == 1
    clamp_data = clamp_calls[0].kwargs["data"]
    assert clamp_data["model"] == "openai/gpt-5.4"
    assert clamp_data["original_output_reserve_tokens"] == DEFAULT_AGENT_MAX_TOKENS
    assert clamp_data["policy_limit_tokens"] == 14_400
    assert clamp_data["clamped_output_reserve_tokens"] == 7_200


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
