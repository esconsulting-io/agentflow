"""Agent Chat coverage for the outbound context budget and its compaction guard.

Covers what the final pre-dispatch guard counts (provider-visible reasoning,
priced exactly once), and how it reacts when the request still does not fit:
compact through the checkpointed path, clamp an output reserve for an unknown
context window, fail closed rather than dispatch an over-budget request, and
refuse to locally compact history a provider still owns.
"""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import LLMCallOverrides, RuntimeContextInvariants
from framework.agents.agent import Agent
from framework.agents.conversation_memory import (
    ChainedContextCompactionUnsupported,
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
    OutboundContextBudgetExceeded,
)
from framework.agents.message_seq import SEQ_KEY
from framework.execution.runtime_context import RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.llm.litellm_service import (
    LiteLLMService,
)
from framework.llm.model_registry import get_model_spec
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.tools.result_bounding import STORED_RESULT_MAX_CHARS, tool_result_budget_tokens
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.component, pytest.mark.regression]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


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
@pytest.mark.parametrize("model", ["anthropic/claude-haiku-4-5-20251001"])
@pytest.mark.parametrize(
    ("mode", "result_count", "expected_error"),
    [
        ("automatic", 6, None),
        ("outbound", 6, None),
        ("recovery", 6, None),
        ("outbound", 12, OutboundContextBudgetExceeded),
        ("outbound", 15, HistoryBudgetExceeded),
    ],
)
async def test_parallel_tool_results_survive_compaction(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    mode: str,
    result_count: int,
    expected_error: type[Exception] | None,
) -> None:
    """A recoverable parallel tool turn must reach the next LLM request intact.

    Six individually permitted 15k-token results exceed Haiku's 80k recent-tail
    target. Twelve exceed the final request budget; fifteen exceed the model window.
    Neither terminal case may dispatch an over-budget request.
    """
    store = _install_checkpoint_store(monkeypatch)
    service = LiteLLMService(enable_cost_tracking=False)
    summarizer = _FakeSummarizerService()
    agent = Agent(
        name=RealTestDataFactory.create_unique_id("ParallelResultAgent"),
        llm_service=service,
        llm_config={"model": model, "temperature": 1.0, "max_tokens": 20},
        max_turns=1,
    )
    manager = agent.memory_manager = ConversationMemoryManager(MemoryConfig(), llm_service=summarizer)
    call_ids = [RealTestDataFactory.create_unique_id("call") for _ in range(result_count)]
    tool_calls = [
        {"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": "{}"}} for call_id in call_ids
    ]
    results = [
        {"role": "tool", "name": "lookup", "tool_call_id": call_id, "content": f"evidence-{index}" + " row" * 15_000}
        for index, call_id in enumerate(call_ids)
    ]
    for result in results:
        assert len(result["content"]) < STORED_RESULT_MAX_CHARS
        assert 10_000 < await manager.count_history_tokens([result], model=model) < tool_result_budget_tokens(model)
    history = [
        {"role": "user", "content": "Earlier context" + " past" * 100_000},
        {"role": "assistant", "content": "I will remember that context."},
        {"role": "user", "content": "Compare the evidence from these lookups."},
        {"role": "assistant", "content": "", "tool_calls": tool_calls},
        *results,
    ]
    for seq, message in enumerate(history, start=1):
        message[SEQ_KEY] = seq
    original = deepcopy(history)
    context = ExecutionContext(call_id=RealTestDataFactory.create_unique_id("root"))
    context.conversation_id = RealTestDataFactory.create_unique_id("conv")
    context.conversation_history = history
    assert await manager.count_history_tokens(history, model=model) > manager.config.compaction_limit_for(model)[1]
    assert await manager.count_history_tokens(history[-result_count - 1 :], model=model) > (
        manager.config.max_history_tokens_for(model)
    )

    async def continue_chat() -> None:
        if mode == "automatic":
            context.conversation_history = await manager.manage_conversation_history(
                history, conversation_id=context.conversation_id, active_model=model
            )
        elif mode == "recovery":
            context.conversation_history = await manager.reactive_recovery(history, model=model)
        async for _event, _payload in agent.chat(
            messages=list(context.conversation_history),
            context=context,
            params=LLMCallOverrides(model=model, max_tokens=20),
            system_messages=[{"role": "system", "content": "Compare the lookup evidence."}],
        ):
            pass

    with patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request:
        if expected_error is not None:
            with pytest.raises(expected_error):
                await continue_chat()
            request.assert_not_awaited()
        else:
            await continue_chat()
            request.assert_awaited_once()
            sent = request.await_args.kwargs["messages"]
            assert [message for message in sent if message.get("role") == "tool"] == [
                {key: value for key, value in result.items() if key != SEQ_KEY} for result in results
            ]
            assert next(message["tool_calls"] for message in sent if message.get("tool_calls")) == tool_calls
            assert all(
                message is results[index] for index, message in enumerate(context.conversation_history[-result_count:])
            )
            assert (
                await manager.count_outbound_context_tokens(sent, tools=None, model=model) + 20
                <= (manager.config.compaction_limit_for(model)[1])
            )
            if mode != "recovery":
                assert store[context.conversation_id]["covered_until_seq"] < history[-result_count - 1][SEQ_KEY]
            assert all("evidence-" not in prompt for prompt in summarizer.prompts)
    assert history == original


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
async def test_context_guard_defers_attachment_body_but_keeps_uuid_manifest() -> None:
    """Attachment context overflow must degrade to explicit UUID retrieval, not a failed turn."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = _guard_agent(service, "AttachmentContextGuardAgent")
    context = ExecutionContext(call_id="guard_attachment", root_call_id="guard_attachment")
    attachment_message = (
        '<turn_context><attached_document id="file-1" file="report.txt" type="file">secret body</attached_document>'
        "</turn_context>"
    )
    tool_message = (
        '<turn_context><attached_document id="file-tool" file="tool.txt" type="file">'
        "tool body</attached_document></turn_context>"
    )

    with (
        patch.object(
            agent.memory_manager,
            "count_outbound_context_tokens",
            new=AsyncMock(side_effect=[10_000_000, 10]),
        ),
        patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request,
    ):
        async for _event, _payload in agent.chat(
            messages=[
                {"role": "user", "content": attachment_message},
                {"role": "tool", "content": tool_message},
            ],
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4", max_tokens=20),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            pass

    request.assert_awaited_once()
    request_content = next(
        message["content"] for message in request.await_args.kwargs["messages"] if message.get("role") == "user"
    )
    assert "secret body" not in request_content
    assert 'id="file-1"' in request_content
    assert 'file="report.txt"' in request_content
    assert 'status="deferred"' in request_content
    assert "read_attachment" in request_content
    request_tool_content = next(
        message["content"] for message in request.await_args.kwargs["messages"] if message.get("role") == "tool"
    )
    assert request_tool_content == tool_message


@pytest.mark.asyncio
async def test_history_budget_deferral_does_not_mutate_cached_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turn-local deferral must not poison the shared conversation-history cache."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = _guard_agent(service, "AttachmentHistoryCacheAgent")

    async def _return(value):
        return value

    async def _load(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent, "_resolve_selected_tool_definitions", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(agent, "_prepare_request_context", lambda request_context, _context: _return(request_context))
    monkeypatch.setattr(
        agent,
        "_resolve_and_enforce_prompt_guardrails",
        lambda **_kwargs: _return(GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(agent, "_build_system_messages", lambda **_kwargs: [])
    monkeypatch.setattr(
        agent,
        "_resolve_runtime_context_invariants",
        lambda _request_context: RuntimeContextInvariants(),
    )
    monkeypatch.setattr(
        "framework.agents.agent.resolve_tenant_model",
        lambda *_args, **_kwargs: _return(SimpleNamespace(model="openai/gpt-5.4", fallback_reason=None)),
    )
    monkeypatch.setattr("framework.agents.agent.ResponseChainManager.load", _load)
    monkeypatch.setattr(
        "framework.agents.agent.start_llmobs_span",
        lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None),
    )
    agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    cached_message = {
        "role": "user",
        "content": (
            '<turn_context><attached_document id="file-1" file="report.txt" type="file">'
            "secret body</attached_document></turn_context>"
        ),
        SEQ_KEY: 1,
    }
    context = ExecutionContext(call_id="history_cache", root_call_id="history_cache")
    context.conversation_history = [cached_message]

    count_history_tokens = AsyncMock(return_value=10_000_000)
    with (
        patch.object(agent.memory_manager, "count_history_tokens", new=count_history_tokens),
        patch.object(agent.memory_manager, "count_outbound_context_tokens", new=AsyncMock(return_value=10)),
    ):
        await agent._prepare_run(
            input="new question",
            context=context,
            execution_start=0.0,
            max_turns=1,
            model="openai/gpt-5.4",
            temperature=None,
            max_tokens=20,
            top_p=None,
            frequency_penalty=None,
            presence_penalty=None,
            response_format=None,
            verbosity=None,
            reasoning_summary=None,
            selected_tools=None,
            request_context=RuntimeContext(memory_enabled=True),
            history_preloaded=True,
            preloaded_last_response=None,
            last_response_prechecked=True,
        )

    count_history_tokens.assert_awaited()
    assert cached_message["content"].endswith("secret body</attached_document></turn_context>")
    assert 'status="deferred"' in context.conversation_history[0]["content"]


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


async def _sent_output_limit(model: str, llm_config: dict[str, Any]) -> int:
    """Run one real agent turn on ``model`` and return the ``max_tokens`` its provider request carries."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="OutputLimitAgent",
        llm_service=service,
        llm_config={"model": model, **llm_config},
        max_turns=1,
    )
    with patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request:
        async for _event, _payload in agent.chat(
            messages=[{"role": "user", "content": "a short question"}],
            context=ExecutionContext(call_id="output_limit", root_call_id="output_limit"),
            params=LLMCallOverrides(model=model),
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            pass
    request.assert_awaited_once()
    return request.await_args.kwargs["max_tokens"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "llm_config", "expected"),
    [
        # No max_tokens: the model's catalog maximum output.
        ("openai/gpt-5.4", {}, 128_000),
        ("anthropic/claude-opus-4-6", {}, 128_000),
        ("anthropic/claude-sonnet-4-6", {}, 64_000),
        ("gemini/gemini-3.1-pro-preview", {}, 65_536),
        # An explicit max_tokens wins over the catalog maximum.
        ("openai/gpt-5.4", {"max_tokens": 2_048}, 2_048),
        # Catalog maxima near the context window are capped at half the 90%
        # compaction limit, so input admitted by the guard plus output fits:
        # 272,000 * 0.9 // 2 and 1,048,576 * 0.9 // 2.
        ("openai/gpt-5.4-mini", {}, 122_400),
        ("openrouter/moonshotai/kimi-k3", {}, 471_859),
    ],
)
async def test_agent_turn_sends_resolved_output_limit(
    monkeypatch: pytest.MonkeyPatch, model: str, llm_config: dict[str, Any], expected: int
) -> None:
    """A turn sends its explicit max_tokens, else the catalog maximum, fitted to the context window."""
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id="tenant-a")

    assert await _sent_output_limit(model, llm_config) == expected


@pytest.mark.asyncio
async def test_agent_turn_without_catalog_output_limit_fails_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model whose catalog entry has no maximum output is never sent with a guessed limit."""
    model = "openai/gpt-5.4"
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id="tenant-a")
    monkeypatch.setattr(get_model_spec(model), "max_tokens", None)

    with pytest.raises(ValueError, match="'openai/gpt-5.4' has no catalog maximum output tokens"):
        await _sent_output_limit(model, {})


@pytest.mark.asyncio
async def test_context_guard_fits_output_limit_for_an_unknown_context_window() -> None:
    """An unregistered window still leaves a positive input budget and a sendable output limit."""
    with patch("framework.agents.conversation_memory.get_model_context_window", return_value=None):
        # 16_000-token fallback window -> 14_400 policy limit; the 128_000
        # catalog maximum would make the input budget negative.
        assert await _sent_output_limit("openai/gpt-5.4", {"temperature": 1.0}) == 7_200


@pytest.mark.asyncio
async def test_xai_chained_request_does_not_locally_compact_provider_owned_history() -> None:
    """A chained xAI request must fail closed instead of compacting dead local state."""
    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(
        name="ChainedContextBudgetAgent",
        llm_service=service,
        llm_config={"model": "xai/grok-4", "temperature": 1.0, "max_tokens": 20},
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload_model", "billed"), [("openai/gpt-5.4", 258), ("openai/gpt-5.5", 0)])
async def test_recorded_encrypted_reasoning_is_counted_once_at_its_billed_size(payload_model, billed) -> None:
    """Ciphertext is never priced next to the recorded reasoning tokens; another model's items are not priced."""
    manager = ConversationMemoryManager()
    plain = [{"role": "assistant", "content": "answer"}]
    recorded = [
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_items": {
                "model": payload_model,
                "items": [{"id": "rs_1", "encrypted_content": "x" * 23_144}],
                "reasoning_tokens": 258,
            },
        }
    ]

    plain_tokens = await manager.count_outbound_context_tokens(plain, tools=None, model="openai/gpt-5.4")
    recorded_tokens = await manager.count_outbound_context_tokens(recorded, tools=None, model="openai/gpt-5.4")

    assert recorded_tokens - plain_tokens == billed
