import asyncio
from datetime import datetime
import json
import threading
import time
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import (
    ChatTurnPayload,
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.cancellation import OperationCancelled
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import USER_TURN_STARTED_AT_KEY, MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from framework.tools.runtime_context import ToolRuntimeContext
from framework.tools.tool import Tool
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = pytest.mark.usefixtures("no_prompt_block_sources")


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


def _assert_user_stopped_result(result: dict) -> None:
    assert result["cancelled"] is True
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED


@pytest.mark.asyncio
async def test_turn_loop_does_not_force_final_response_after_tool_cancellation(monkeypatch):
    agent = Agent(name="CancellationAgent", llm_config={"model": "openai/gpt-5.4"})
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_force_guard",
        root_call_id="agent_root_force_guard",
        cancellation_token=token,
    )
    run_state = _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=None,  # type: ignore[arg-type]
        executor=None,  # type: ignore[arg-type]
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=1,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="cancel during tool",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )
    forced_final_called = False

    async def _cancel_after_tool_dispatch(**_kwargs):
        token.set()
        run_state.turn_state.turn += 1
        yield None, TurnOutcome.CONTINUE

    async def _forced_final_turn(**_kwargs):
        nonlocal forced_final_called
        forced_final_called = True
        yield None

    monkeypatch.setattr(agent, "_run_turn", _cancel_after_tool_dispatch)
    monkeypatch.setattr(agent, "_run_forced_final_turn", _forced_final_turn)

    with pytest.raises(OperationCancelled):
        async for _ in agent._run_turn_loop(context=context, run_state=run_state):
            pass

    assert forced_final_called is False


class _ToolCallingAgent(Agent):
    def __init__(self):
        super().__init__(
            name="CancellationToolAgent",
            enable_reflection=False,
            max_turns=4,
        )
        self.chat_calls = 0

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        self.chat_calls += 1
        if self.chat_calls > 1:
            raise AssertionError("Agent should not request another LLM turn after cancellation")
        yield (
            None,
            ChatTurnPayload(
                final_response="Starting the lookup.",
                tool_calls=[
                    {
                        "id": "tool_call_hang",
                        "type": "function",
                        "function": {
                            "name": "search_web",
                            "arguments": '{"query":"test"}',
                        },
                    }
                ],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )


class _FollowUpAgent(Agent):
    def __init__(self):
        super().__init__(
            name="CancellationFollowUpAgent",
            enable_reflection=False,
            max_turns=1,
        )

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        assistant_tool_turns = [
            message
            for message in messages
            if message.get("role") == MessageRole.ASSISTANT and message.get("tool_calls")
        ]
        tool_messages = [message for message in messages if message.get("role") == MessageRole.TOOL]

        assert len(assistant_tool_turns) == 1
        assert {tool_call["id"] for tool_call in assistant_tool_turns[0]["tool_calls"]} == {"tool_call_hang"}
        assert len(tool_messages) == 1
        assert tool_messages[0]["tool_call_id"] == "tool_call_hang"
        _assert_user_stopped_result(json.loads(tool_messages[0]["content"]))
        user_messages = [message for message in messages if message.get("role") == MessageRole.USER]
        # Every run stamps its newest message with a ``<sent_at/>`` anchor; the
        # user's own text follows it.
        # This stub overrides ``chat``, so it sees the pre-injection history:
        # the send time rides as a sidecar here and becomes a ``<sent_at/>``
        # anchor only on the LLM-bound copy the real ``chat`` builds.
        assert {key: value for key, value in user_messages[-1].items() if key != USER_TURN_STARTED_AT_KEY} == {
            "role": MessageRole.USER,
            "content": "what next?",
        }
        assert isinstance(user_messages[-1][USER_TURN_STARTED_AT_KEY], datetime)

        yield (
            Event.delta(
                call_id=context.call_id,
                content="Follow-up works.",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            ),
            None,
        )
        yield (
            None,
            ChatTurnPayload(
                final_response="Follow-up works.",
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )


@pytest.mark.asyncio
async def test_root_agent_run_stops_promptly_during_silent_blocking_tool():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def search_web(query: str, *, runtime: ToolRuntimeContext):  # noqa: ARG001
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"ok": True}

    agent = _ToolCallingAgent()
    agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    agent.register_tool(
        Tool(
            name="search_web",
            description="Hanging search tool",
            func=search_web,
            secure_execution=False,
            strict_runtime_contract=True,
        )
    )
    token = asyncio.Event()
    conversation_history = []

    async def _collect_events():
        return [
            event
            async for event in agent.run(
                input="please search",
                call_id="agent_root_tool_cancel",
                root_call_id="agent_root_tool_cancel",
                stream=True,
                cancellation_token=token,
                conversation_history=conversation_history,
            )
        ]

    collect_task = asyncio.create_task(_collect_events())
    await asyncio.wait_for(started.wait(), timeout=5.0)

    token.set()
    events = await asyncio.wait_for(collect_task, timeout=1.0)

    assert cancelled.is_set()
    assert agent.chat_calls == 1
    assert any(
        event.type == EventType.END
        and isinstance(event.content.get("result"), dict)
        and event.content["result"].get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for event in events
    )
    tool_messages = [message for message in conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tool_call_hang"
    _assert_user_stopped_result(json.loads(tool_messages[0]["content"]))

    follow_up_agent = _FollowUpAgent()
    follow_up_agent.memory_manager.manage_conversation_history = AsyncMock(
        side_effect=lambda history, **_kwargs: history
    )

    follow_up_events = [
        event
        async for event in follow_up_agent.run(
            input="what next?",
            call_id="agent_root_tool_cancel_follow_up",
            root_call_id="agent_root_tool_cancel_follow_up",
            stream=True,
            conversation_history=conversation_history,
        )
    ]

    assert any(
        event.type == EventType.END and event.content["result"] == "Follow-up works." for event in follow_up_events
    )


@pytest.mark.asyncio
async def test_root_agent_run_stops_promptly_during_sync_blocking_tool():
    started = threading.Event()
    release = threading.Event()

    def search_web(query: str, *, runtime: ToolRuntimeContext):  # noqa: ARG001
        started.set()
        release.wait(timeout=5.0)
        return {"released": release.is_set()}

    agent = _ToolCallingAgent()
    agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    agent.register_tool(
        Tool(
            name="search_web",
            description="Sync hanging search tool",
            func=search_web,
            secure_execution=False,
            strict_runtime_contract=True,
        )
    )
    token = asyncio.Event()
    conversation_history = []

    async def _collect_events():
        return [
            event
            async for event in agent.run(
                input="please search",
                call_id="agent_root_sync_tool_cancel",
                root_call_id="agent_root_sync_tool_cancel",
                stream=True,
                cancellation_token=token,
                conversation_history=conversation_history,
            )
        ]

    collect_task = asyncio.create_task(_collect_events())
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()

    began_cancel = time.monotonic()
    token.set()
    events = await asyncio.wait_for(collect_task, timeout=0.5)
    release.set()
    await asyncio.sleep(0.05)

    assert time.monotonic() - began_cancel < 0.5
    assert agent.chat_calls == 1
    assert any(
        event.type == EventType.END
        and isinstance(event.content.get("result"), dict)
        and event.content["result"].get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for event in events
    )
    tool_messages = [message for message in conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tool_call_hang"
    _assert_user_stopped_result(json.loads(tool_messages[0]["content"]))


class _RaisingExecutor:
    """Executor stub whose ``execute`` emits a tool ERROR event (the tool
    raised) so ``_dispatch_tool_calls`` exits its stream normally — exercising
    the deferred pre-tool persistence gather under a failing tool turn.
    """

    async def execute(self, *, tool_calls, context, **_kwargs):
        yield Event.error(
            call_id=tool_calls[0]["id"],
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            error_message="tool boom",
            error_type="RuntimeError",
        )


@pytest.mark.asyncio
async def test_pre_tool_persistence_recorded_when_tool_raises(monkeypatch):
    """Item 4: the pre-tool reasoning/text writes are deferred to overlap with
    tool execution but must still be awaited (and recorded) on every exit path
    — including a tool turn that ends in a tool ERROR.
    """
    agent = Agent(name="DeferPersistAgent", enable_reflection=False, llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="agent_root_defer",
        root_call_id="agent_root_defer",
        conversation_id="conv_defer",
    )
    run_state = _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=None,  # type: ignore[arg-type]
        executor=_RaisingExecutor(),  # type: ignore[arg-type]
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=4,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="run a tool",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )
    turn_result = ChatTurnResult(
        content="Calling the tool now.",
        tool_calls=[
            {
                "id": "tool_call_x",
                "type": "function",
                "function": {"name": "search_web", "arguments": "{}"},
            }
        ],
        reasoning="",
        content_start_seq=0,
        reasoning_start_seq=None,
        durable_text_part_id=None,
    )

    persisted = asyncio.Event()

    async def _record_turn_text(**_kwargs):
        # Simulate a DB round-trip so a non-awaited task would be detectable.
        await asyncio.sleep(0)
        persisted.set()

    monkeypatch.setattr(agent, "_complete_or_record_turn_text", _record_turn_text)

    events = [
        event
        async for event in agent._dispatch_tool_calls(
            context=context,
            run_state=run_state,
            turn_result=turn_result,
            buffered_events=[],
        )
    ]

    # The tool ERROR reached the consumer and the deferred pre-tool text write
    # was awaited to completion before _dispatch_tool_calls returned.
    assert any(event.type == EventType.ERROR and event.call_id == "tool_call_x" for event in events)
    assert persisted.is_set()


class _CancelledSubAgentTerminalExecutor:
    """Executor stub that, once the run is already cancelled, emits a sub-agent
    terminal ``Event.end`` carrying the batch ``tool_call_id`` (a verbose
    sub-agent run under ``execute_as_tool(call_id=tool_call_id)`` ends this way),
    plus some nested chatter the cancel filter must suppress.
    """

    async def execute(self, *, tool_calls, context, **_kwargs):
        sub_agent_call_id = tool_calls[0]["id"]
        yield Event.delta(
            call_id="nested_chatter",
            content="should be dropped",
            parent_call_id=sub_agent_call_id,
            root_call_id=context.root_call_id,
        )
        yield Event.end(
            call_id=sub_agent_call_id,
            result="sub-agent done",
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
        )


@pytest.mark.asyncio
async def test_cancelled_dispatch_forwards_sub_agent_terminal_end(monkeypatch):
    """A verbose sub-agent's terminal END carries the batch tool_call_id; on
    cancel the dispatch filter must forward it (so the client spinner clears)
    while still dropping unrelated nested chatter.
    """
    agent = Agent(name="CancelForwardAgent", enable_reflection=False, llm_config={"model": "openai/gpt-5.4"})
    token = asyncio.Event()
    token.set()
    context = ExecutionContext(
        call_id="agent_root_forward_end",
        root_call_id="agent_root_forward_end",
        cancellation_token=token,
    )
    run_state = _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=None,  # type: ignore[arg-type]
        executor=_CancelledSubAgentTerminalExecutor(),  # type: ignore[arg-type]
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=4,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="delegate then cancel",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )
    turn_result = ChatTurnResult(
        content="",
        tool_calls=[
            {
                "id": "sub_agent_call_1",
                "type": "function",
                "function": {"name": "research_sub_agent", "arguments": "{}"},
            }
        ],
        reasoning="",
        content_start_seq=0,
        reasoning_start_seq=None,
        durable_text_part_id=None,
    )

    events = []
    with pytest.raises(OperationCancelled):
        async for event in agent._dispatch_tool_calls(
            context=context,
            run_state=run_state,
            turn_result=turn_result,
            buffered_events=[],
        ):
            events.append(event)

    assert any(event.type == EventType.END and event.call_id == "sub_agent_call_1" for event in events), (
        "sub-agent terminal END for the batch tool_call_id must be forwarded on cancel"
    )
    assert not any(event.call_id == "nested_chatter" for event in events), "nested chatter must be suppressed on cancel"


@pytest.mark.asyncio
async def test_silent_model_stop_survives_agent_trace_teardown_without_another_turn(monkeypatch):
    from types import SimpleNamespace

    from framework.llm.litellm_service import LiteLLMService
    from framework.utils.async_tasks import drain_background_tasks

    started = asyncio.Event()
    receipt = asyncio.Event()
    token = asyncio.Event()
    service = LiteLLMService()
    accounting = AsyncMock(return_value=SimpleNamespace(input_tokens=8, output_tokens=2, total_cost=0.01))
    calls = []

    async def provider():
        started.set()
        await receipt.wait()
        yield SimpleNamespace(
            id="receipt",
            model="openai/gpt-5.4",
            choices=[],
            usage=SimpleNamespace(prompt_tokens=8, completion_tokens=2),
        )

    class SilentModelAgent(Agent):
        async def chat(self, messages, context, **kwargs):
            calls.append(context.call_id)
            async for _ in service._wrap_stream_with_metrics(
                provider(),
                [],
                "openai/gpt-5.4",
                context,
                True,
                provider_dispatch_attempt=ProviderDispatchAttempt("dispatch-1", "tenant-123", "usage-1"),
            ):
                pass
            yield (
                None,
                ChatTurnPayload(
                    final_response="Unexpected completion",
                    tool_calls=[],
                    reasoning_summary=None,
                    thinking_blocks=None,
                    reasoning_items=None,
                ),
            )

    agent = SilentModelAgent(
        name="SilentCancellationAgent", enable_reflection=False, llm_config={"model": "openai/gpt-5.4"}
    )
    agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    monkeypatch.setattr(service, "_record_stream_usage_accounting", accounting)
    monkeypatch.setattr(service, "_finalize_stream_observability", lambda **_kwargs: None)

    async def collect():
        return [event async for event in agent.run("test stop", call_id="silent-root", cancellation_token=token)]

    task = asyncio.create_task(collect())
    await asyncio.wait_for(started.wait(), 5)
    token.set()
    try:
        events = await asyncio.wait_for(task, 1)
        ends = [event for event in events if event.type == EventType.END and event.call_id == "silent-root"]
        assert len(ends) == 1
        _assert_user_stopped_result(ends[0].content["result"])
        assert not [event for event in events if event.type == EventType.ERROR]
        assert calls == ["silent-root"]
        accounting.assert_not_awaited()
    finally:
        receipt.set()
        await drain_background_tasks(timeout=2)
    accounting.assert_awaited_once()
