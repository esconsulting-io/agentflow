"""Tests for declarative ``progress_updates`` on the ``@sub_agent`` decorator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.agents._models import ChatTurnResult
from agentflow_core.models.executable import ExecutionContext
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401
from tests.fixtures.turn_steps import ScriptedTurnSteps

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("no_prompt_block_sources")]


def _scripted_loop(model_turn) -> dict[str, Any]:  # noqa: ANN001
    """Constructor overrides that run the real agent loop with one scripted model turn and no LLM."""
    return {
        "llm_service": SimpleNamespace(),
        "llm_config": {"model": "openai/gpt-5.4"},
        "max_turns": 1,
        "turn_steps": ScriptedTurnSteps(model_turn=model_turn),
    }


def _final_answer(context: ExecutionContext, content: str) -> ChatTurnResult:
    return ChatTurnResult(
        content=content,
        tool_calls=[],
        reasoning="",
        content_start_seq=context.next_seq(),
        reasoning_start_seq=None,
        finish_reason="stop",
    )


@pytest.fixture(autouse=True)
def _fast_progress_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agentflow_core.tools.progress.PROGRESS_UPDATE_INTERVAL_SECONDS", 0.05)


async def test_sub_agent_decorator_stores_progress_phrases() -> None:
    """``@sub_agent`` populates the class-level progress attributes."""
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.decorators import sub_agent

    @sub_agent(
        name="TestProgressSubAgent",
        progress_updates=(
            ProgressPhrase(phase="x", status="x-status"),
            ProgressPhrase(phase="y", status="y-status"),
        ),
        icon="cpu_chip",
    )
    class TestProgressSubAgent(SubAgent):
        """Test sub-agent."""

    assert len(TestProgressSubAgent._sub_agent_definition.progress_phrases) == 2
    assert TestProgressSubAgent._sub_agent_definition.progress_phrases[0].phase == "x"


async def test_builtin_sub_agents_declare_progress_phrases() -> None:
    """Every built-in sub-agent keeps non-verbose delegations visibly alive."""
    from agentflow_core.bundled.agents.default_sub_agent import DefaultSubAgent
    from agentflow_core.bundled.agents.research_agent import ResearchAgent
    from agentflow_core.bundled.agents.slack_agent import SlackAgent

    sub_agent_classes = (
        DefaultSubAgent,
        ResearchAgent,
        SlackAgent,
    )

    for sub_agent_class in sub_agent_classes:
        phrases = sub_agent_class._sub_agent_definition.progress_phrases
        assert len(phrases) >= 2, f"{sub_agent_class.__name__} must declare progress_updates"
        assert all(phrase.phase and phrase.status for phrase in phrases)


async def test_sub_agent_decorator_normalizes_tuple_form() -> None:
    """Decorator accepts ``(phase, status)`` tuples and normalizes them."""
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.decorators import sub_agent

    @sub_agent(
        name="TestTupleSubAgent",
        progress_updates=(("step", "Stepping..."),),
        icon="cpu_chip",
    )
    class TestTupleSubAgent(SubAgent):
        """Test sub-agent."""

    phrases = TestTupleSubAgent._sub_agent_definition.progress_phrases
    assert phrases[0].phase == "step"
    assert phrases[0].status == "Stepping..."


async def test_sub_agent_do_wraps_inner_events_with_progress() -> None:
    """``SubAgent._do`` emits ToolProgress deltas alongside the inner ``Agent._do`` event stream."""
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.decorators import sub_agent
    from agentflow_core.models.executable import Event, EventMetadata, EventType, ExecutionContext

    inner_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def _model_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        inner_started.set()
        yield Event.delta(call_id=context.call_id, content="hello", seq=context.next_seq()), None
        await allow_finish.wait()
        yield None, _final_answer(context, "hello")

    @sub_agent(
        name="ProgressDoTestSubAgent",
        progress_updates=(
            ProgressPhrase(phase="thinking", status="Thinking..."),
            ProgressPhrase(phase="working", status="Working..."),
        ),
        icon="cpu_chip",
    )
    class ProgressDoTestSubAgent(SubAgent):
        """Test sub-agent."""

    agent = ProgressDoTestSubAgent(**_scripted_loop(_model_turn))
    context = ExecutionContext(
        call_id="call-sub-1",
        parent_call_id="parent-1",
        root_call_id="parent-1",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )

    collected: list[Any] = []
    progress_seen = asyncio.Event()

    async def _drain() -> None:
        async for event in agent._do(input='{"message": "go"}', context=context):
            collected.append(event)
            if isinstance(event.content, dict) and event.content.get("type") == "tool_progress":
                progress_seen.set()

    drain_task = asyncio.create_task(_drain())
    await asyncio.wait_for(inner_started.wait(), timeout=2.0)
    # Finish only once the emitter has delivered a progress event alongside the inner stream.
    await progress_seen.wait()
    allow_finish.set()
    await asyncio.wait_for(drain_task, timeout=2.0)

    progress_events = [
        e
        for e in collected
        if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
    ]
    assert progress_events, "expected progress deltas alongside the inner Agent stream"
    assert progress_events[0].content["phase"] == "thinking"

    # Inner events also reach the consumer.
    text_deltas = [e for e in collected if e.type == EventType.DELTA and e.content == "hello"]
    assert len(text_deltas) == 1
    assert any(e.type == EventType.END for e in collected)


async def test_sub_agent_drains_pending_progress_on_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Items queued by the emitter at the moment the inner iterator finishes must reach the consumer.

    The race the drain protects against: the emitter task and the inner iterator
    race in ``asyncio.wait(FIRST_COMPLETED)``. When the inner task wins with
    ``StopAsyncIteration``, any items the emitter pushed onto the queue between
    the previous loop turn and this one would otherwise be abandoned.

    Patch ``DeclarativeProgressEmitter`` with a stub whose queue is pre-populated
    with several payloads and whose start/stop are no-ops. The inner iterator
    finishes immediately. After ``_do`` returns, the queue must be empty (all
    payloads drained) and every payload must have surfaced as a progress event.
    """
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.decorators import sub_agent
    from agentflow_core.models.executable import EventMetadata, EventType, ExecutionContext
    from agentflow_core.tools.progress import ToolProgress

    pending_payloads = [ToolProgress(phase=f"phase-{i}", status=f"status-{i}") for i in range(4)]

    class _StubEmitter:
        """Drop-in for ``DeclarativeProgressEmitter`` that pre-fills the queue.

        ``_run`` is a no-op so the emitter does not race the consumer — every
        payload is in the queue before ``_do`` even starts. The inner iterator
        finishes on the first iteration, forcing the drain branch to deliver
        the rest.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._queue: asyncio.Queue[ToolProgress] = asyncio.Queue(maxsize=8)
            for payload in pending_payloads:
                self._queue.put_nowait(payload)

        @property
        def queue(self) -> asyncio.Queue[ToolProgress]:
            return self._queue

        def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr("agentflow_core.agents.sub_agent.DeclarativeProgressEmitter", _StubEmitter)

    async def _model_turn(request):  # noqa: ANN001, ANN202
        # The inner loop answers at once: every queued payload still has to reach
        # the consumer via the drain step, since the normal queue/inner race
        # would otherwise stop when the inner stream ends.
        yield None, _final_answer(request.context, "done")

    @sub_agent(
        name="DrainTestSubAgent",
        progress_updates=(ProgressPhrase(phase="ignored", status="Stub overrides me"),),
        icon="cpu_chip",
    )
    class DrainTestSubAgent(SubAgent):
        """Test sub-agent."""

    agent = DrainTestSubAgent(**_scripted_loop(_model_turn))
    context = ExecutionContext(
        call_id="call-sub-drain",
        parent_call_id="parent-drain",
        root_call_id="parent-drain",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )

    collected: list[Any] = []
    async for event in agent._do(input='{"message": "go"}', context=context):
        collected.append(event)

    progress_events = [
        event
        for event in collected
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") == "tool_progress"
    ]

    phases_seen = [event.content["phase"] for event in progress_events]
    expected_phases = [payload.phase for payload in pending_payloads]
    assert phases_seen == expected_phases, (
        f"drain must deliver every pre-queued payload in FIFO order; expected {expected_phases}, got {phases_seen}"
    )


async def test_sub_agent_do_no_progress_when_phrases_empty() -> None:
    """Without declared ``progress_updates`` the wrapper is a pure pass-through."""
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.decorators import sub_agent
    from agentflow_core.models.executable import EventMetadata, EventType, ExecutionContext

    async def _model_turn(request):  # noqa: ANN001, ANN202
        yield None, _final_answer(request.context, "quick")

    @sub_agent(name="NoProgressSubAgent", icon="cpu_chip")
    class NoProgressSubAgent(SubAgent):
        """Test sub-agent."""

    agent = NoProgressSubAgent(**_scripted_loop(_model_turn))
    context = ExecutionContext(
        call_id="call-sub-2",
        parent_call_id="parent-2",
        root_call_id="parent-2",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )
    collected: list[Any] = []
    async for event in agent._do(input='{"message": "go"}', context=context):
        collected.append(event)

    progress_events = [
        e
        for e in collected
        if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
    ]
    assert progress_events == []


async def test_paused_sub_agent_backpressures_its_producer_and_closes_in_the_owner_task():
    from contextvars import ContextVar

    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.decorators import sub_agent
    from agentflow_core.models.executable import Event

    owner = ContextVar("sub_agent_progress_owner", default="caller")
    closed = asyncio.Event()
    produced = []

    async def _model_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        token = owner.set("producer")
        try:
            for index in range(2000):
                produced.append(index)
                yield Event.delta(call_id=context.call_id, content=f"chunk-{index}", seq=context.next_seq()), None
            yield None, _final_answer(context, "done")
        finally:
            # Reset must happen in the task that entered the actual agent loop.
            owner.reset(token)
            closed.set()

    @sub_agent(
        name="BackpressuredChild",
        icon="cpu_chip",
        progress_updates=(ProgressPhrase(phase="working", status="Working"),),
    )
    class BackpressuredChild(SubAgent):
        pass

    stream = BackpressuredChild(**_scripted_loop(_model_turn))._do("work", ExecutionContext(call_id="paused-child"))
    try:
        await asyncio.wait_for(anext(stream), timeout=2)
        assert 1 <= len(produced) <= 202, "a paused consumer allowed unbounded child generation"
        assert not closed.is_set()
    finally:
        await asyncio.wait_for(stream.aclose(), timeout=2)
    assert closed.is_set() and owner.get() == "caller"
