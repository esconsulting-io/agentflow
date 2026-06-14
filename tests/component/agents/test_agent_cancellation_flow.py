import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import (
    ChatTurnPayload,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.cancellation import OperationCancelled
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.tool import Tool


@pytest.mark.asyncio
async def test_turn_loop_does_not_force_final_response_after_tool_cancellation(monkeypatch):
    agent = Agent(name="CancellationAgent")
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_force_guard",
        root_call_id="agent_root_force_guard",
        cancellation_token=token,
    )
    run_state = _RunState(
        request_context=RuntimeContext(),
        response_chain=None,  # type: ignore[arg-type]
        executor=None,  # type: ignore[arg-type]
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=1,
        max_reflection_attempts=0,
        effective_capabilities={"planning": False, "reflection": False},
        normalized_user_input="cancel during tool",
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
            enable_planning=False,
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
            enable_planning=False,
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
        assert json.loads(tool_messages[0]["content"])["error_type"] == "OperationCancelled"
        assert messages[-1] == {"role": MessageRole.USER, "content": "what next?"}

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

    async def search_web(query: str, cancellation_token: asyncio.Event | None = None):  # noqa: ARG001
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
        event.type == EventType.ERROR and event.content["error_type"] == "OperationCancelled" for event in events
    )
    tool_messages = [message for message in conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tool_call_hang"
    assert json.loads(tool_messages[0]["content"])["error_type"] == "OperationCancelled"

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

    def search_web(query: str, cancellation_token: asyncio.Event | None = None):  # noqa: ARG001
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
        event.type == EventType.ERROR and event.content["error_type"] == "OperationCancelled" for event in events
    )
    tool_messages = [message for message in conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tool_call_hang"
    assert json.loads(tool_messages[0]["content"])["error_type"] == "OperationCancelled"
