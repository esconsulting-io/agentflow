"""Agent Chat coverage for the one pre-request compaction check.

Covers what the check counts (provider-visible reasoning, priced exactly once,
only when sent), and how it reacts when the request does not fit: compact
everything before the current turn into one handoff through the checkpointed
path, drop a provider-held response chain, clamp an output reserve for an
unknown context window, and fail closed rather than dispatch an over-budget
request. A long conversation compacts once, keeps its ids and keeps replying;
a checkpoint stored in the earlier summary format still loads and replies.
"""

from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.conversation_memory import ConversationMemoryManager, OutboundContextBudgetExceeded
from agentflow_core.agents.memory_checkpoint import MemoryCheckpoint, conversation_summary_message
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import ReasoningReplayScope
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tool_results.result_bounding import STORED_RESULT_MAX_CHARS, tool_result_budget_tokens
from tests.fixtures.agent_chat import model_turn_inputs
from tests.fixtures.session_database import SESSION_TENANT
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.real_data_factory import RealTestDataFactory


@pytest.fixture(autouse=True)
def _summary_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini", SUMMARY_MODEL}),
        tenant_id=SESSION_TENANT,
    )


# A model without native compaction, so compaction writes E3's handoff summary.
SUMMARY_MODEL = "openrouter/openai/gpt-5.4"


def _scope(model: str) -> ReasoningReplayScope:
    return ReasoningReplayScope(model=model, provider_account="scope-1", tools_digest="d")


def _provenance(model: str) -> dict:
    return {"model": model, "account": "scope-1", "tools_digest": "d"}


async def test_outbound_context_budget_counts_provider_visible_reasoning() -> None:
    """The final guard must include reasoning payloads LiteLLM otherwise ignores."""
    manager = ConversationMemoryManager()
    plain = [{"role": "assistant", "content": "answer"}]
    anthropic = [
        {
            "role": "assistant",
            "content": "answer",
            "thinking_blocks": [{"type": "thinking", "thinking": "think " * 2_000, "signature": "signed"}],
            "reasoning_provenance": _provenance("anthropic/claude-sonnet-4-5-20250929"),
        }
    ]
    openai = [
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_items": {"items": [{"encrypted_content": "encrypted " * 2_000}], "reasoning_tokens": 500},
            "reasoning_provenance": _provenance("openai/gpt-5.4"),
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
            "reasoning_provenance": _provenance("openrouter/deepseek/deepseek-v4-pro"),
        }
    ]

    plain_tokens = await manager.count_outbound_context_tokens(
        plain,
        tools=None,
        model="anthropic/claude-sonnet-4-5-20250929",
        replay_scope=_scope("anthropic/claude-sonnet-4-5-20250929"),
    )
    anthropic_tokens = await manager.count_outbound_context_tokens(
        anthropic,
        tools=None,
        model="anthropic/claude-sonnet-4-5-20250929",
        replay_scope=_scope("anthropic/claude-sonnet-4-5-20250929"),
    )
    openai_tokens = await manager.count_outbound_context_tokens(
        openai, tools=None, model="openai/gpt-5.4", replay_scope=_scope("openai/gpt-5.4")
    )
    deepseek_plain_tokens = await manager.count_outbound_context_tokens(
        plain,
        tools=None,
        model="openrouter/deepseek/deepseek-v4-pro",
        replay_scope=_scope("openrouter/deepseek/deepseek-v4-pro"),
    )
    deepseek_tokens = await manager.count_outbound_context_tokens(
        deepseek,
        tools=None,
        model="openrouter/deepseek/deepseek-v4-pro",
        replay_scope=_scope("openrouter/deepseek/deepseek-v4-pro"),
    )

    assert anthropic_tokens > plain_tokens
    # Encrypted reasoning is priced at its billed reasoning tokens, not its ciphertext.
    assert (
        openai_tokens
        - await manager.count_outbound_context_tokens(
            plain, tools=None, model="openai/gpt-5.4", replay_scope=_scope("openai/gpt-5.4")
        )
        == 500
    )
    assert deepseek_tokens > deepseek_plain_tokens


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
            "reasoning_provenance": _provenance(anthropic_model),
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
            "reasoning_provenance": _provenance(deepseek_model),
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

    blocks_only_tokens = await manager.count_outbound_context_tokens(
        blocks_only, tools=None, model=anthropic_model, replay_scope=_scope(anthropic_model)
    )
    blocks_and_raw_field_tokens = await manager.count_outbound_context_tokens(
        blocks_and_raw_field, tools=None, model=anthropic_model, replay_scope=_scope(anthropic_model)
    )
    plain_tokens = await manager.count_outbound_context_tokens(
        plain, tools=None, model=anthropic_model, replay_scope=_scope(anthropic_model)
    )
    plain_with_raw_field_tokens = await manager.count_outbound_context_tokens(
        plain_with_raw_field, tools=None, model=anthropic_model, replay_scope=_scope(anthropic_model)
    )
    deepseek_tokens = await manager.count_outbound_context_tokens(
        deepseek_tool_turn, tools=None, model=deepseek_model, replay_scope=_scope(deepseek_model)
    )
    deepseek_dispatched_tokens = await manager.count_outbound_context_tokens(
        deepseek_dispatched_shape, tools=None, model=deepseek_model, replay_scope=_scope(deepseek_model)
    )
    deepseek_without_reasoning_tokens = await manager.count_outbound_context_tokens(
        deepseek_without_reasoning, tools=None, model=deepseek_model, replay_scope=_scope(deepseek_model)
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
        self.requests: list[dict[str, Any]] = []

    async def create_response(self, *, messages, model, response_metadata, compact, **kwargs):
        """The provider's ``/responses/compact`` output for a native-compaction model."""
        assert compact is True
        self.requests.append({"messages": messages, "model": model, **kwargs})
        response_metadata["compaction_output"] = {
            "items": [{"type": "compaction", "id": "cmp_1", "encrypted_content": f"enc-{len(self.requests)}"}],
            "output_tokens": 40,
        }
        response_metadata["_reasoning_provenance"] = {"model": model, "account": None, "tools_digest": "d"}

    async def create_chat_completion(self, *, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        self.requests.append({"messages": messages, **kwargs})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _guard_agent(service: LiteLLMService, name: str) -> Agent:
    return Agent(
        name=name,
        llm_service=service,
        llm_config={"model": SUMMARY_MODEL, "temperature": 1.0, "max_tokens": 20},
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
    monkeypatch.setattr(SystemEventStore, "add_system_event_part", staticmethod(_add_system_event_part))
    return store


@pytest.mark.parametrize("model", ["anthropic/claude-haiku-4-5-20251001"])
@pytest.mark.parametrize(
    ("mode", "result_count", "expected_error"),
    [
        ("outbound", 6, None),
        ("outbound", 12, OutboundContextBudgetExceeded),
        ("outbound", 15, OutboundContextBudgetExceeded),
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
    service = LiteLLMService()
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

    async def continue_chat() -> None:
        async for _event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=list(context.conversation_history),
                context=context,
                params=LLMCallOverrides(model=model, max_tokens=20),
                system_messages=[{"role": "system", "content": "Compare the lookup evidence."}],
            )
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
                await manager.count_outbound_context_tokens(sent, tools=None, model=model, replay_scope=_scope(model))
                + 20
                <= (manager.config.compaction_limit_for(model)[1])
            )
            assert store[context.conversation_id]["covered_until_seq"] < history[-result_count - 1][SEQ_KEY]
            assert all("evidence-" not in prompt for prompt in summarizer.prompts)
    assert history == original


async def test_context_guard_compacts_through_the_checkpointed_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-request check is the only compactor, so it must persist a checkpoint the next turn windows.

    The handoff is written by the request's own model with the same system
    messages and tools (not callable), and the provider receives system + one
    handoff message + the current turn.
    """
    store = _install_checkpoint_store(monkeypatch)
    service = LiteLLMService()
    agent = Agent(name="CheckpointedGuardAgent", llm_service=service, llm_config={"model": SUMMARY_MODEL}, max_turns=1)
    summarizer = _FakeSummarizerService()
    agent.memory_manager = ConversationMemoryManager(MemoryConfig(keep_messages=2), llm_service=summarizer)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]

    context = ExecutionContext(call_id="guard_checkpoint", root_call_id="guard_checkpoint")
    context.conversation_id = "conv_guard_checkpoint"
    context.conversation_history = _seeded_history()

    with (
        patch.object(
            agent.memory_manager,
            "count_outbound_context_tokens",
            new=AsyncMock(side_effect=[10_000_000, 1_000, 900_000]),
        ),
        patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request,
    ):
        progress = []
        async for event, _payload in agent.chat(
            messages=list(context.conversation_history),
            context=context,
            params=LLMCallOverrides(model=SUMMARY_MODEL),
            tools=tools,
            system_messages=[{"role": "system", "content": "assembled instructions"}],
        ):
            if event and isinstance(event.content, dict) and event.content.get("type") == "tool_progress":
                progress.append(
                    (event.content["phase"], event.content["status"], len(summarizer.requests), request.await_count)
                )

    # A late start or missing reset would leave a generic or stale spinner during the wrong request.
    assert progress[:2] == [
        ("compacting", "Summarizing earlier messages", 0, 0),
        ("resuming", "Continuing the response", 1, 0),
    ]

    # The handoff request is the conversation's own request shape.
    (summary_request,) = summarizer.requests
    assert summary_request["model"] == SUMMARY_MODEL
    assert summary_request["messages"][0] == {"role": "system", "content": "assembled instructions"}
    assert summary_request["tools"] == tools and summary_request["tool_choice"] == "none"
    # The checkpoint persisted everything before the current turn ("turn 8").
    assert store["conv_guard_checkpoint"]["summary_text"] == "summary-1"
    assert store["conv_guard_checkpoint"]["covered_until_seq"] == 7
    assert store["conv_guard_checkpoint"]["recent_user_messages"] == ["turn 6", "turn 7"]
    request.assert_awaited_once()
    # The rebuilt request leaves 45k of its 945k policy budget, above the reserve.
    assert request.await_args.kwargs["max_tokens"] == 45_000
    sent = request.await_args.kwargs["messages"]
    assert [message["role"] for message in sent] == ["system", "user", "user"]
    assert "<conversation_summary>\nsummary-1\n</conversation_summary>" in sent[1]["content"]
    assert sent[2]["content"].endswith("turn 8")


async def test_context_guard_defers_attachment_body_but_keeps_uuid_manifest() -> None:
    """Attachment context overflow must degrade to explicit UUID retrieval, not a failed turn."""
    service = LiteLLMService()
    agent = _guard_agent(service, "AttachmentContextGuardAgent")
    context = ExecutionContext(call_id="guard_attachment", root_call_id="guard_attachment")
    attachment_message = (
        '<turn_context><attached_document id="file-1" file="report.txt" type="file">'
        + "secret body" * 100
        + "</attached_document>"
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
            **model_turn_inputs(
                agent,
                messages=[
                    {"role": "user", "content": attachment_message},
                    {"role": "tool", "content": tool_message},
                ],
                context=context,
                params=LLMCallOverrides(model=SUMMARY_MODEL, max_tokens=20),
                system_messages=[{"role": "system", "content": "assembled instructions"}],
            )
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


async def test_context_guard_raises_when_compaction_cannot_fit_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request still over budget after checkpointed compaction is terminal."""
    _install_checkpoint_store(monkeypatch)
    service = LiteLLMService()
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
            new=AsyncMock(side_effect=[10_000_000, 1_000, 9_000_000]),
        ),
        patch.object(service, "create_response", new=AsyncMock()) as request,
        pytest.raises(OutboundContextBudgetExceeded, match="exceeds the"),
    ):
        async for _event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=list(context.conversation_history),
                context=context,
                params=LLMCallOverrides(model=SUMMARY_MODEL, max_tokens=20),
                system_messages=[{"role": "system", "content": "assembled instructions"}],
            )
        ):
            pass

    request.assert_not_awaited()


async def _sent_output_limit(
    model: str, llm_config: dict[str, Any], *, input_tokens: int | None = None, call_limit: int | None = None
) -> int:
    """Run one real agent turn on ``model`` and return the ``max_tokens`` its provider request carries."""
    service = LiteLLMService()
    agent = Agent(
        name="OutputLimitAgent",
        llm_service=service,
        llm_config={"model": model, **llm_config},
        max_turns=1,
    )
    if input_tokens is not None:
        agent.memory_manager.count_outbound_context_tokens = AsyncMock(return_value=input_tokens)
    with patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request:
        async for _event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=[{"role": "user", "content": "a short question"}],
                context=ExecutionContext(call_id="output_limit", root_call_id="output_limit"),
                params=LLMCallOverrides(model=model, max_tokens=call_limit),
                system_messages=[{"role": "system", "content": "assembled instructions"}],
            )
        ):
            pass
    request.assert_awaited_once()
    return request.await_args.kwargs["max_tokens"]


@pytest.mark.parametrize(
    ("input_tokens", "configured", "override", "expected"),
    [
        (122_400, None, None, 122_400),
        (180_000, None, None, 64_800),
        (212_032, None, None, 32_768),
        (212_033, None, None, None),
        (180_801, 64_000, None, None),
        (180_801, 64_000, 8_192, 8_192),
        (180_801, None, 64_000, None),
    ],
)
async def test_long_turn_fits_output_to_remaining_space_without_silently_cutting_explicit_limits(
    monkeypatch, input_tokens, configured, override, expected
):
    model = "openai/gpt-5.4-mini"
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id=SESSION_TENANT)
    config = {"max_tokens": configured} if configured else {}
    call = _sent_output_limit(model, config, input_tokens=input_tokens, call_limit=override)
    if expected is None:
        with pytest.raises(OutboundContextBudgetExceeded) as error:
            await call
        assert error.value.output_reserve_tokens == (override or configured or 32_768)
    else:
        assert await call == expected


async def test_explicit_thinking_budget_keeps_room_for_answer_tokens(monkeypatch):
    model = "anthropic/claude-haiku-4-5-20251001"
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id=SESSION_TENANT)
    config = {"reasoning": {"mode": "budget", "reasoning_budget_tokens": 8192}}
    assert await _sent_output_limit(model, config, input_tokens=139_040) == 40_960
    with pytest.raises(OutboundContextBudgetExceeded) as error:
        await _sent_output_limit(model, config, input_tokens=139_041)
    assert error.value.output_reserve_tokens == 40_960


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
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id=SESSION_TENANT)

    assert await _sent_output_limit(model, llm_config) == expected


async def test_agent_turn_without_catalog_output_limit_fails_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model whose catalog entry has no maximum output is never sent with a guessed limit."""
    model = "openai/gpt-5.4"
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}), tenant_id=SESSION_TENANT)
    monkeypatch.setattr(get_model_spec(model), "max_tokens", None)

    with pytest.raises(ValueError, match="'openai/gpt-5.4' has no catalog maximum output tokens"):
        await _sent_output_limit(model, {})


async def test_context_guard_fits_output_limit_for_an_unknown_context_window() -> None:
    """An unregistered window still leaves a positive input budget and a sendable output limit."""
    with patch("agentflow_core.llm.memory_config.get_model_context_window", return_value=None):
        # 16_000-token fallback window -> 14_400 policy limit; the 128_000
        # catalog maximum would make the input budget negative.
        assert await _sent_output_limit("openai/gpt-5.4", {"temperature": 1.0}) == 7_200


def _long_turn(index: int) -> list[dict[str, Any]]:
    """One user turn with a tool call that writes an artifact, then a reply."""
    call_id = f"call_turn_{index:02d}"
    artifact_id = f"art_{index:012x}"
    return [
        {"role": "user", "content": f"Request {index}: keep the budget under ${index},000. " + "detail " * 400},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"query": f"vendor {index}"})},
                }
            ],
        },
        {"role": "tool", "name": "lookup", "tool_call_id": call_id, "content": f"Saved {artifact_id}. " + "row " * 400},
        {"role": "assistant", "content": f"Turn {index} done; see {artifact_id}."},
    ]


async def test_long_conversation_compacts_once_and_keeps_replying(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation that crosses the threshold compacts once, carries its ids, and keeps replying.

    Real token counting against a 10k-token window: the first turns fit, one
    turn crosses the threshold and compacts, later turns build on the handoff
    without compacting again. Each provider request after compaction starts
    with system + the handoff + the current turn, never an assistant turn.
    """
    model = SUMMARY_MODEL
    store = _install_checkpoint_store(monkeypatch)
    monkeypatch.setattr("agentflow_core.llm.memory_config.get_model_context_window", lambda _model: 10_000)
    service = LiteLLMService()
    agent = _guard_agent(service, "LongConversationAgent")
    summarizer = _FakeSummarizerService()
    agent.memory_manager = ConversationMemoryManager(
        MemoryConfig(keep_messages=3, summary_max_tokens=1_000), llm_service=summarizer
    )
    conversation_id = RealTestDataFactory.create_unique_id("conv_long")
    history: list[dict[str, Any]] = []
    seq = 0
    sent_requests: list[list[dict[str, Any]]] = []
    coverage: list[int | None] = []

    def stamp(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal seq
        for message in messages:
            seq += 1
            message[SEQ_KEY] = seq
        return messages

    async def provider(**kwargs):
        sent_requests.append(kwargs["messages"])
        return _guard_provider_stream()

    for index in range(1, 13):
        turn = stamp(_long_turn(index))
        context = ExecutionContext(call_id=f"long_{index}", root_call_id=f"long_{index}")
        context.conversation_id = conversation_id
        checkpoint = store.get(conversation_id)
        # The next turn's history window, as chat preparation builds it from storage.
        windowed = (
            [conversation_summary_message(MemoryCheckpoint.model_validate(checkpoint))]
            + [message for message in history if message[SEQ_KEY] > checkpoint["covered_until_seq"]]
            if checkpoint
            else list(history)
        )
        context.conversation_history = windowed + [turn[0]]
        with patch.object(service, "create_response", new=AsyncMock(side_effect=provider)):
            async for _event, _payload in agent.chat(
                messages=list(context.conversation_history),
                context=context,
                params=LLMCallOverrides(model=model, max_tokens=500),
                system_messages=[{"role": "system", "content": "You help plan purchases."}],
            ):
                pass
        history.extend(turn)
        coverage.append(store.get(conversation_id, {}).get("covered_until_seq"))

    assert len(sent_requests) == 12, "every turn must still reach the provider"
    assert len({seq for seq in coverage if seq is not None}) == 1, f"expected exactly one compaction: {coverage}"
    assert coverage[0] is None
    checkpoint = MemoryCheckpoint.model_validate(store[conversation_id])
    reference_ids = {reference.id for reference in checkpoint.references}
    covered_turns = [i for i in range(1, 13) if f"call_turn_{i:02d}" in reference_ids]
    assert covered_turns, "summarized tool calls must be carried by id"
    assert {f"art_{i:012x}" for i in covered_turns} <= reference_ids
    assert checkpoint.recent_user_messages[-1].startswith(f"Request {covered_turns[-1]}:")
    # The summarizer saw tool-call arguments, not only tool names.
    assert '{"query": "vendor 1"}' in summarizer.prompts[0]
    first_compacted = len(sent_requests) - next(
        i for i, request in enumerate(reversed(sent_requests)) if "<conversation_summary>" not in str(request)
    )
    for request in sent_requests[first_compacted:]:
        assert request[0]["role"] == "system"
        assert "<conversation_summary>" in request[1]["content"]
        assert "art_000000000001" in request[1]["content"]
        assert request[2]["role"] == "user"


async def test_checkpoint_in_the_earlier_summary_format_loads_and_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation compacted before the handoff format still windows, replies, and is rewritten once."""
    from agentflow_core.agents.root_history import root_history_checkpoint

    store = _install_checkpoint_store(monkeypatch)
    conversation_id = "conv_earlier_format"
    stored = {
        "summary_text": "The user is comparing three vendors; budget $4,000.",
        "covered_until_seq": 4,
        "summarized_images": [],
        "fingerprint": {
            "summary_model": "openai/gpt-5.4-mini",
            "prompt_version": "conversation-summary-v2",
            "retention_policy": "keep_messages:5",
        },
        "updated_at": "2026-11-01T00:00:00+00:00",
    }
    store[conversation_id] = stored
    checkpoint = root_history_checkpoint(SimpleNamespace(metadata={"llm_memory_checkpoint": stored}))
    assert checkpoint is not None and checkpoint.covered_until_seq == 4
    tail = [
        {"role": "user", "content": "Shortlist vendor B.", SEQ_KEY: 5},
        {"role": "assistant", "content": "Vendor B shortlisted.", SEQ_KEY: 6},
        {"role": "user", "content": "Draft the email to vendor B.", SEQ_KEY: 7},
    ]
    service = LiteLLMService()
    agent = _guard_agent(service, "EarlierFormatAgent")
    summarizer = _FakeSummarizerService()
    agent.memory_manager = ConversationMemoryManager(MemoryConfig(keep_messages=2), llm_service=summarizer)

    async def reply(token_counts: list[int]) -> list[dict[str, Any]]:
        context = ExecutionContext(call_id="earlier_format", root_call_id="earlier_format")
        context.conversation_id = conversation_id
        context.conversation_history = [conversation_summary_message(checkpoint), *deepcopy(tail)]
        with (
            patch.object(
                agent.memory_manager, "count_outbound_context_tokens", new=AsyncMock(side_effect=token_counts)
            ),
            patch.object(service, "create_response", new=AsyncMock(return_value=_guard_provider_stream())) as request,
        ):
            async for _event, _payload in agent.chat(
                messages=list(context.conversation_history),
                context=context,
                params=LLMCallOverrides(model=SUMMARY_MODEL, max_tokens=20),
                system_messages=[{"role": "system", "content": "assembled instructions"}],
            ):
                pass
        request.assert_awaited_once()
        return request.await_args.kwargs["messages"]

    # Under budget the stored summary is sent as written.
    sent = await reply([10])
    assert "The user is comparing three vendors; budget $4,000." in sent[1]["content"]
    assert summarizer.requests == []

    # Over budget the earlier summary becomes the previous handoff of one rewrite.
    sent = await reply([10_000_000, 1_000, 10])
    assert (
        "<previous_handoff>\nThe user is comparing three vendors; budget $4,000.\n</previous_handoff>"
        in (summarizer.prompts[0])
    )
    rewritten = MemoryCheckpoint.model_validate(store[conversation_id])
    assert rewritten.fingerprint is not None and rewritten.fingerprint.prompt_version == "conversation-handoff-v3"
    assert rewritten.covered_until_seq == 6
    assert rewritten.recent_user_messages == ["Shortlist vendor B."]
    assert sent[2]["content"].endswith("Draft the email to vendor B.")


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
                "items": [{"id": "rs_1", "encrypted_content": "x" * 23_144}],
                "reasoning_tokens": 258,
            },
            "reasoning_provenance": _provenance(payload_model),
        }
    ]

    plain_tokens = await manager.count_outbound_context_tokens(
        plain, tools=None, model="openai/gpt-5.4", replay_scope=_scope("openai/gpt-5.4")
    )
    recorded_tokens = await manager.count_outbound_context_tokens(
        recorded, tools=None, model="openai/gpt-5.4", replay_scope=_scope("openai/gpt-5.4")
    )

    assert recorded_tokens - plain_tokens == billed


async def test_every_turns_encrypted_reasoning_is_counted_at_its_billed_size() -> None:
    """Dispatch replays every turn's encrypted items, earlier user turns included, so each is priced once."""
    manager = ConversationMemoryManager()
    model = "openai/gpt-5.4"

    def tool_turn(call_id: str, tokens: int) -> list[dict]:
        return [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                "reasoning_items": {
                    "items": [{"id": f"rs_{call_id}", "encrypted_content": "x" * 20_000, "next_call_id": call_id}],
                    "reasoning_tokens": tokens,
                },
                "reasoning_provenance": _provenance(model),
            },
            {"role": "tool", "tool_call_id": call_id, "content": "ok"},
        ]

    with_reasoning = [
        {"role": "user", "content": "first"},
        *tool_turn("call_1", 120),
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "second"},
        *tool_turn("call_2", 80),
    ]
    without_reasoning = [
        {key: value for key, value in message.items() if key not in {"reasoning_items", "reasoning_provenance"}}
        for message in with_reasoning
    ]

    counted = await manager.count_outbound_context_tokens(
        with_reasoning, tools=None, model=model, replay_scope=_scope(model)
    )
    plain = await manager.count_outbound_context_tokens(
        without_reasoning, tools=None, model=model, replay_scope=_scope(model)
    )

    assert counted - plain == 120 + 80


@pytest.mark.parametrize(
    ("model", "provenance", "message_key", "artifact"),
    [
        (
            "openai/gpt-5.4",
            {"model": "openai/gpt-5.4", "account": "other-scope", "tools_digest": "d"},
            "reasoning_items",
            {"items": [{"id": "rs_1", "encrypted_content": "x" * 20_000}], "reasoning_tokens": 500},
        ),
        (
            "anthropic/claude-fable-5-2",
            {"model": "anthropic/claude-fable-5-2", "account": "scope-1", "tools_digest": "tools-before"},
            "thinking_blocks",
            [{"type": "thinking", "thinking": "think " * 2_000, "signature": "sig"}],
        ),
    ],
)
async def test_reasoning_the_dispatch_fence_withholds_counts_nothing(model, provenance, message_key, artifact) -> None:
    """Another account's encrypted items, or Fable 5.2 thinking from another tool set, are neither sent nor counted."""
    from agentflow_core.llm.model_dispatch import _fence_reasoning_artifacts

    manager = ConversationMemoryManager()
    scope = ReasoningReplayScope(model=model, provider_account="scope-1", tools_digest="d")
    plain = {"role": "assistant", "content": "answer"}
    carrying = {**plain, message_key: artifact, "reasoning_provenance": provenance}

    counted = await manager.count_outbound_context_tokens([carrying], tools=None, model=model, replay_scope=scope)
    assert counted == await manager.count_outbound_context_tokens([plain], tools=None, model=model, replay_scope=scope)

    dispatched = dict(carrying)
    _fence_reasoning_artifacts(
        dispatched,
        target_model=model,
        provider_account=scope.provider_account,
        tools_digest=scope.tools_digest,
        response_metadata={},
    )
    assert message_key not in dispatched


@pytest.mark.asyncio
async def test_replayed_native_compaction_counts_every_item_dispatch_sends() -> None:
    """A provider-kept assistant item is counted like the user items; the compaction item at its billed size."""
    from agentflow_core.agents.memory_checkpoint import (
        MemoryCheckpoint,
        NativeCompactionProvenance,
        NativeCompactionRecord,
        conversation_summary_message,
    )
    from agentflow_core.llm.reasoning import ReasoningReplayScope

    model = "openai/gpt-5.4"
    scope = ReasoningReplayScope(model=model, provider_account="acct", tools_digest="d")
    kept_reply = "Supplier 3 quoted the lowest price for the next quarter. " * 40

    def summary(items: list[dict[str, Any]]) -> dict[str, Any]:
        record = NativeCompactionRecord(
            provenance=NativeCompactionProvenance(model=model, account="acct", tools_digest="d"),
            items=[*items, {"type": "compaction", "id": "cmp_1", "encrypted_content": "enc-" + "x" * 4_000}],
            billed_tokens=40,
        )
        return conversation_summary_message(MemoryCheckpoint(summary_text="s", native_compaction=record))

    user_item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Plan the review."}]}
    reply_item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": kept_reply}]}
    manager = ConversationMemoryManager(MemoryConfig(keep_messages=2))

    async def count(message: dict[str, Any]) -> int:
        return await manager.count_outbound_context_tokens([message], tools=None, model=model, replay_scope=scope)

    without_reply = await count(summary([user_item]))
    with_reply = await count(summary([user_item, reply_item]))
    assert with_reply - without_reply >= 300
    # The ciphertext is never counted as text: the compaction item costs its 40 billed tokens.
    assert without_reply < 200
