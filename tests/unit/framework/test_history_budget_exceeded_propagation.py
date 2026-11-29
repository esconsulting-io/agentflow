"""Tests for ``HistoryBudgetExceeded`` user-facing surfacing and stream-open recovery.

When the pre-request context check cannot compact history into the budget,
``HistoryBudgetExceeded`` propagates from the agent loop. The streaming path
emits a structured ``Event.error`` BEFORE re-raising. A provider context-window
error is terminal; only a stale response id is recovered by reopening.
"""

from types import SimpleNamespace

import litellm
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.conversation_memory import HistoryBudgetExceeded
from framework.agents.message_seq import SEQ_KEY
from framework.llm.litellm_service import InvalidPreviousResponseIdError
from framework.models.enums import MessageRole
from framework.models.executable import EventType, ExecutionContext
from framework.registry import tool_registry
from framework.services.conversation_service import ConversationService
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_prompt_block_sources")]


def _make_context() -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_id="conv_propagation",
        message_id="m1",
        conversation_history=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "u1"},
        ],
    )


def _make_response_chain_context() -> ExecutionContext:
    context = ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_history=[
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "follow up"},
        ],
    )
    context.add_custom_metric("last_response_id", "resp_stale")
    context.add_custom_metric("last_response_provider", "openai")
    context.add_custom_metric("last_response_model", "openai/gpt-5.4")
    return context


def _context_window_error() -> litellm.exceptions.ContextWindowExceededError:
    return litellm.exceptions.ContextWindowExceededError(
        message="window exceeded",
        model="openai/gpt-5.4",
        llm_provider="openai",
    )


def _stale_response_id_error(previous_response_id: str = "resp_stale") -> InvalidPreviousResponseIdError:
    return InvalidPreviousResponseIdError(
        model="openai/gpt-5.4",
        previous_response_id=previous_response_id,
        cause=RuntimeError(f"Response with id={previous_response_id} not found"),
    )


async def _text_stream(content: str = "ok"):
    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


async def _drain_agent_chat(agent: Agent, context: ExecutionContext, events: list | None = None) -> list:
    events = [] if events is None else events
    async for event, _payload in agent.chat(
        messages=list(context.conversation_history or []),
        context=context,
        params=LLMCallOverrides(model="openai/gpt-5.4"),
        tools=[],
        system_messages=[],
    ):
        if event is not None:
            events.append(event)
    return events


def _open_stream_attempts(events: list) -> int:
    for event in events:
        phase_name = event.metadata.additional_data.get("phase_name") if event.metadata else None
        if event.type == EventType.END and phase_name == "prepare_model_stream":
            return event.content["result"]["attempts"]
    raise AssertionError("expected prepare_model_stream end event")


@pytest.mark.asyncio
async def test_streaming_path_emits_event_error_before_reraise(monkeypatch):
    """When compaction in the pre-request check raises HistoryBudgetExceeded,
    the chat loop yields a structured Event.error with
    error_type='HistoryBudgetExceeded' BEFORE re-raising so the streaming relay
    surfaces a clean terminal event to the client, and nothing is dispatched."""
    agent = Agent(name="TestAgent")
    dispatched: list[dict] = []

    async def _create_response(**kwargs):
        dispatched.append(kwargs)
        return _text_stream()

    async def _over_budget(*_args, **_kwargs):
        return 10_000_000

    async def _failing_compaction(*_args, **_kwargs):
        raise HistoryBudgetExceeded(
            message_tokens=50_000,
            budget_tokens=4_000,
            model="openai/gpt-5.4",
        )

    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)
    monkeypatch.setattr(agent.memory_manager, "count_outbound_context_tokens", _over_budget)
    monkeypatch.setattr(agent.memory_manager, "compact_history", _failing_compaction)

    context = _make_context()
    events = []
    with pytest.raises(HistoryBudgetExceeded):
        async for event, _payload in agent.chat(
            messages=[
                {"role": "system", "content": "system"},
                {"role": "user", "content": "hi"},
            ],
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
        ):
            if event is not None:
                events.append(event)

    assert dispatched == []
    error_events = [ev for ev in events if ev.type == EventType.ERROR]
    assert error_events, "expected an Event.error before re-raise"
    err = error_events[-1]
    assert err.content.get("error_type") == "HistoryBudgetExceeded"
    assert "exceeds" in err.content.get("error_message", "").lower()
    assert "50000" in err.content.get("error_message", "") or "50,000" in err.content.get("error_message", "")


@pytest.mark.asyncio
async def test_turn_start_eviction_runs_before_the_first_model_request(monkeypatch):
    """Fails when the scope's persisted evictions are not replayed before the first request is measured and sent."""
    agent = Agent(name="TestAgent")

    def _is_evictable(tool_name: str, _tenant_id: str | None = None) -> bool:
        return tool_name == "heavy_tool"

    class _Stop(Exception):
        pass

    captured: dict[str, str] = {}

    async def _capture(**kwargs):
        captured["tool_content"] = next(
            message["content"] for message in kwargs["messages"] if message.get("role") == "tool"
        )
        raise _Stop

    async def _watermark(conversation_id: str, scope_key: str | None) -> int:
        assert (conversation_id, scope_key) == ("conv_propagation", None)
        return 7

    monkeypatch.setattr(tool_registry, "is_evictable", _is_evictable)
    monkeypatch.setattr(agent.llm_service, "create_response", _capture)
    monkeypatch.setattr(ConversationService, "get_tool_result_eviction_watermark", _watermark)

    context = _make_context()
    context.conversation_history.extend(
        [
            {
                "role": MessageRole.TOOL,
                "name": "heavy_tool",
                "tool_call_id": "cache_token_budget",
                "content": "x" * 6000,
                SEQ_KEY: 7,
            },
            {"role": MessageRole.USER, "content": "follow up"},
            {"role": MessageRole.USER, "content": "second follow up"},
        ]
    )

    with pytest.raises(_Stop):
        async for _event in agent._do("new question", context, model="openai/gpt-5.4"):
            pass

    assert captured["tool_content"] == (
        "[Evicted heavy_tool result. To re-fetch, call get_cached_result with cache_id='cache_token_budget'.]"
    )


@pytest.mark.asyncio
async def test_provider_context_window_error_is_terminal(monkeypatch):
    """A provider context-window error ends the request: one dispatch, no compaction, history unchanged."""
    agent = Agent(name="TestAgent")
    context = _make_context()
    original_history = list(context.conversation_history or [])
    calls = 0
    compactions = 0

    async def _compact_history(*_args, **_kwargs):
        nonlocal compactions
        compactions += 1

    async def _create_response(**_kwargs):
        nonlocal calls
        calls += 1
        raise _context_window_error()

    monkeypatch.setattr(agent.memory_manager, "compact_history", _compact_history)
    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)

    with pytest.raises(litellm.exceptions.ContextWindowExceededError):
        await _drain_agent_chat(agent, context)

    assert calls == 1
    assert compactions == 0
    assert context.conversation_history == original_history


@pytest.mark.asyncio
async def test_second_stale_response_id_after_recovery_stays_terminal(monkeypatch):
    agent = Agent(name="TestAgent")
    context = _make_response_chain_context()
    response_metadata_attempts: list[dict[str, object]] = []

    async def _create_response(**kwargs):
        response_metadata = dict(kwargs["response_metadata"])
        response_metadata_attempts.append(response_metadata)
        raise _stale_response_id_error(response_metadata.get("previous_response_id", "resp_stale_again"))

    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)

    with pytest.raises(InvalidPreviousResponseIdError):
        await _drain_agent_chat(agent, context)

    assert response_metadata_attempts == [
        {"previous_response_id": "resp_stale"},
        {},
    ]
    assert "last_response_id" not in context.custom_metrics
