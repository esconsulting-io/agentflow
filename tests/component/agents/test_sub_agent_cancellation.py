"""
Sub-agent cancellation propagation.

Regression for the bug where a ``cancel_call(parent_call_id)`` reached the
parent's loop but NOT a nested sub-agent dispatched via ``execute_as_tool``.
Before the fix, the sub-agent kept running, burning tenant budget and emitting
tool calls the client would never see.

``execute_as_tool`` is the path used by tools that dispatch a ``SubAgent``
directly (e.g. ``model_council`` → ``ModelCouncilAgent``). The bug: the wrapper never
forwarded ``cancellation_token`` into ``self.run()``, so ``Executable.run``
would register a fresh token under the sub-agent's own ``call_id`` and the
parent's cancel signal never reached it.

Tests use the real agent loop and real cancellation machinery (no mocks on
that path). LLM and DB calls aren't exercised because the sub-agent's
``_do`` is overridden with a polling sleep loop — the test's only concern is
whether cancellation reaches the child before its loop runs to completion.
"""

import asyncio
import json
import threading
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import ChatTurnPayload
from framework.agents.sub_agent import SubAgent
from framework.cancellation import (
    ACTIVE_CALLS,
    OperationCancelled,
    cancel_call,
    deregister_call,
    register_call,
)
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from framework.tools.runtime_context import ToolRuntimeContext
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [
    pytest.mark.usefixtures("no_prompt_block_sources"),
    pytest.mark.core,
    pytest.mark.sub_agents,
    pytest.mark.streaming,
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


def _assert_user_stopped_result(result: dict) -> None:
    assert result["cancelled"] is True
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED


class _PollingSubAgent(SubAgent):
    """Sub-agent whose ``_do`` polls the cancellation token on a tight loop.

    Mirrors the real poll cadence in ``Agent._do`` / ``Agent.chat`` (between
    turns, between LLM chunks, before tool dispatch) with a simple sleep so
    the test runs deterministically without needing an LLM. The test only
    cares whether the polled token flips, not what would have been emitted.
    """

    def __init__(self, name: str = "PollingSub", *, max_sleeps: int = 100):
        super().__init__(name=name, description="polls cancellation token")
        self._max_sleeps = max_sleeps
        self.observed_cancelled = False
        self.sleep_iterations = 0

    async def _do(self, _input, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        try:
            for _ in range(self._max_sleeps):
                if context.cancellation_token and context.cancellation_token.is_set():
                    raise OperationCancelled(context.call_id)
                self.sleep_iterations += 1
                await asyncio.sleep(0.02)
            # Never reached when cancellation works — but emit something so
            # a bug ("loop finished before cancel arrived") surfaces as a
            # clear completion rather than a hang.
            yield Event.delta(
                call_id=context.call_id,
                content="completed-without-cancel",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )
        except OperationCancelled:
            self.observed_cancelled = True
            raise


class _SyncToolCallingSubAgent(SubAgent):
    def __init__(self):
        super().__init__(
            name="SyncToolCallingSub",
            description="calls a sync blocking tool",
            enable_reflection=False,
            max_turns=4,
        )
        self.chat_calls = 0

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        self.chat_calls += 1
        if self.chat_calls > 1:
            raise AssertionError("Sub-agent should not request another LLM turn after cancellation")
        yield (
            None,
            ChatTurnPayload(
                final_response="Starting lookup.",
                tool_calls=[
                    {
                        "id": "sub_sync_tool_call",
                        "type": "function",
                        "function": {
                            "name": "blocking_lookup",
                            "arguments": '{"query":"test"}',
                        },
                    }
                ],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )


@pytest.fixture(autouse=True)
def _clean_active_calls():
    """Ensure the global ACTIVE_CALLS registry is empty around each test."""
    ACTIVE_CALLS.clear()
    yield
    ACTIVE_CALLS.clear()


@pytest.mark.asyncio
async def test_execute_as_tool_forwards_cancellation_to_sub_agent_loop():
    """Cancelling the parent call must raise OperationCancelled inside the
    sub-agent's ``_do`` loop before the loop would otherwise run to completion.

    ``Executable.run`` catches the OperationCancelled inside the sub-agent and
    converts it to a cancelled END event on the stream, so the outer consumer sees a
    clean termination rather than a re-raised exception. The contract we verify
    is that the *sub-agent's own loop* observed the cancel — that's the signal
    that no further LLM calls or tool dispatches will be issued for this call.
    """
    sub = _PollingSubAgent()
    parent_call_id = build_call_id("parent")
    parent_token = await register_call(parent_call_id)

    async def _consume():
        async for _ in sub.execute_as_tool(
            message="go",
            parent_call_id=parent_call_id,
            root_call_id=parent_call_id,
            cancellation_token=parent_token,
        ):
            pass

    task = asyncio.create_task(_consume())
    # Give the sub-agent a few polling iterations so the race between
    # "cancel arrives" and "loop hasn't started yet" is exercised.
    await asyncio.sleep(0.1)
    assert await cancel_call(parent_call_id) is True
    await task

    assert sub.observed_cancelled, "Sub-agent's _do must observe OperationCancelled"
    assert sub.sleep_iterations < sub._max_sleeps, "Sub-agent loop ran to completion past the cancel"


@pytest.mark.asyncio
async def test_execute_as_tool_without_token_isolates_sub_agent():
    """Opt-in guard: ``execute_as_tool`` without a ``cancellation_token`` kwarg
    must NOT silently pick up some ambient token (e.g. a ContextVar). The
    sub-agent's loop registers its own token and runs to natural completion.

    Pins the contract that the cancellation_token is explicit per-call. If a
    future change auto-threads it via a hidden channel, this test catches the
    behavioural shift before it masks a different bug class.
    """
    sub = _PollingSubAgent(max_sleeps=5)  # short loop — completes quickly
    parent_call_id = build_call_id("parent")
    await register_call(parent_call_id)

    async def _consume():
        async for _ in sub.execute_as_tool(
            message="go",
            parent_call_id=parent_call_id,
            root_call_id=parent_call_id,
            # cancellation_token intentionally omitted
        ):
            pass

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.02)
    assert await cancel_call(parent_call_id) is True
    await task

    # Parent's token flipped, but it never reached the child.
    assert sub.observed_cancelled is False
    assert sub.sleep_iterations == 5
    # Sub-agent self-registered a token during run(); drain the registry so
    # the autouse fixture's post-test clear isn't racing against live state.
    for call_id in list(ACTIVE_CALLS):
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_execute_as_tool_cancels_sync_tool_called_by_sub_agent_without_waiting(monkeypatch):
    # The tool thread signals the loop directly, so waiting for it never needs
    # another executor worker beside the one the blocked tool occupies.
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    monkeypatch.setattr(
        "framework.agents._prompt_mixin.load_db_prompt_blocks",
        AsyncMock(return_value=[]),
    )

    def blocking_lookup(query: str, *, runtime: ToolRuntimeContext):  # noqa: ARG001
        loop.call_soon_threadsafe(started.set)
        release.wait()
        loop.call_soon_threadsafe(finished.set)
        return {"released": True}

    sub = _SyncToolCallingSubAgent()
    sub.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    sub.register_tool(
        Tool(
            name="blocking_lookup",
            description="Sync blocking lookup",
            func=blocking_lookup,
            secure_execution=False,
            strict_runtime_contract=True,
        )
    )
    parent_token = asyncio.Event()
    parent_call_id = build_call_id("parent")
    conversation_history: list[dict] = []

    async def _consume():
        return [
            event
            async for event in sub.execute_as_tool(
                message="go",
                parent_call_id=parent_call_id,
                root_call_id=parent_call_id,
                cancellation_token=parent_token,
                conversation_history=conversation_history,
            )
        ]

    task = asyncio.create_task(_consume())
    await started.wait()

    parent_token.set()
    # The tool thread stays blocked until ``release`` is set below, so the
    # sub-agent can only finish here if cancellation does not wait for it.
    events = await task
    assert not finished.is_set()
    release.set()
    await finished.wait()

    assert sub.chat_calls == 1
    assert any(
        event.type == EventType.END
        and isinstance(event.content.get("result"), dict)
        and event.content["result"].get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for event in events
        if isinstance(event.content, dict)
    )
    tool_messages = [message for message in conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "sub_sync_tool_call"
    _assert_user_stopped_result(json.loads(tool_messages[0]["content"]))
