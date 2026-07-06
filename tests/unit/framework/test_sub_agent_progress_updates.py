"""Tests for declarative ``progress_updates`` on the ``@sub_agent`` decorator."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_sub_agent_decorator_stores_progress_phrases() -> None:
    """``@sub_agent`` populates the class-level progress attributes."""
    from framework.agents.sub_agent import SubAgent
    from framework.artifacts import ProgressPhrase
    from framework.decorators import sub_agent

    @sub_agent(
        name="TestProgressSubAgent",
        progress_updates=(
            ProgressPhrase(phase="x", status="x-status"),
            ProgressPhrase(phase="y", status="y-status"),
        ),
        progress_update_interval_seconds=2.5,
        randomize_progress=True,
    )
    class TestProgressSubAgent(SubAgent):
        """Test sub-agent."""

    assert len(TestProgressSubAgent._sub_agent_progress_phrases) == 2
    assert TestProgressSubAgent._sub_agent_progress_phrases[0].phase == "x"
    assert TestProgressSubAgent._sub_agent_progress_interval == 2.5
    assert TestProgressSubAgent._sub_agent_progress_randomize is True


async def test_builtin_sub_agents_declare_progress_phrases() -> None:
    """Every built-in sub-agent keeps non-verbose delegations visibly alive."""
    from agents.default_sub_agent import DefaultSubAgent
    from agents.emails_agent import EmailsAgent
    from agents.meetings_agent import MeetingsAgent
    from agents.records_agent import RecordsAgent
    from agents.research_agent import ResearchAgent
    from agents.slack_agent import SlackAgent
    from agents.snowflake_agent import SnowflakeAgent
    from agents.tasks_agent import TasksAgent

    sub_agent_classes = (
        DefaultSubAgent,
        EmailsAgent,
        MeetingsAgent,
        RecordsAgent,
        ResearchAgent,
        SlackAgent,
        SnowflakeAgent,
        TasksAgent,
    )

    for sub_agent_class in sub_agent_classes:
        phrases = getattr(sub_agent_class, "_sub_agent_progress_phrases", ())
        assert len(phrases) >= 2, f"{sub_agent_class.__name__} must declare progress_updates"
        assert all(phrase.phase and phrase.status for phrase in phrases)


async def test_sub_agent_decorator_normalizes_tuple_form() -> None:
    """Decorator accepts ``(phase, status)`` tuples and normalizes them."""
    from framework.agents.sub_agent import SubAgent
    from framework.decorators import sub_agent

    @sub_agent(
        name="TestTupleSubAgent",
        progress_updates=(("step", "Stepping..."),),
    )
    class TestTupleSubAgent(SubAgent):
        """Test sub-agent."""

    phrases = TestTupleSubAgent._sub_agent_progress_phrases
    assert phrases[0].phase == "step"
    assert phrases[0].status == "Stepping..."


async def test_sub_agent_decorator_rejects_invalid_interval() -> None:
    """Zero or negative interval raises at decoration time."""
    from framework.agents.sub_agent import SubAgent
    from framework.decorators import sub_agent

    with pytest.raises(ValueError, match="greater than zero"):

        @sub_agent(
            name="BadIntervalSubAgent",
            progress_updates=(("a", "alpha"),),
            progress_update_interval_seconds=0,
        )
        class _BadIntervalSubAgent(SubAgent):
            """Test sub-agent."""


async def test_sub_agent_do_wraps_inner_events_with_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SubAgent._do`` emits ToolProgress deltas alongside the inner ``Agent._do`` event stream."""
    from framework.agents.sub_agent import SubAgent
    from framework.artifacts import ProgressPhrase
    from framework.decorators import sub_agent
    from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext

    inner_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def _fake_inner_do(self: SubAgent, message: str, context: ExecutionContext, **kwargs: Any):
        inner_started.set()
        yield Event.delta(
            call_id=context.call_id,
            content="hello",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )
        await allow_finish.wait()
        yield Event.end(
            call_id=context.call_id,
            result="done",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    # Patch ``Agent._do`` (the super() target) on the SubAgent class.
    monkeypatch.setattr("framework.agents.agent.Agent._do", _fake_inner_do)

    @sub_agent(
        name="ProgressDoTestSubAgent",
        progress_updates=(
            ProgressPhrase(phase="thinking", status="Thinking..."),
            ProgressPhrase(phase="working", status="Working..."),
        ),
        progress_update_interval_seconds=0.05,
        randomize_progress=False,
    )
    class ProgressDoTestSubAgent(SubAgent):
        """Test sub-agent."""

    agent = ProgressDoTestSubAgent()
    context = ExecutionContext(
        call_id="call-sub-1",
        parent_call_id="parent-1",
        root_call_id="parent-1",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )

    collected: list[Any] = []

    async def _drain() -> None:
        async for event in agent._do(input='{"message": "go"}', context=context):
            collected.append(event)

    drain_task = asyncio.create_task(_drain())
    await asyncio.wait_for(inner_started.wait(), timeout=2.0)
    await asyncio.sleep(0.15)  # Let the emitter advance.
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
    from framework.agents.sub_agent import SubAgent
    from framework.artifacts import ProgressPhrase
    from framework.decorators import sub_agent
    from framework.models.executable import EventMetadata, EventType, ExecutionContext
    from framework.tools.progress import ToolProgress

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

    monkeypatch.setattr("framework.agents.sub_agent.DeclarativeProgressEmitter", _StubEmitter)

    async def _fake_inner_do(self: SubAgent, message: str, context: ExecutionContext, **kwargs: Any):
        # Inner finishes immediately — every queued payload still has to reach
        # the consumer via the drain step, since the normal queue/inner race
        # would otherwise stop on the first ``StopAsyncIteration``.
        if False:
            yield  # pragma: no cover — keeps this function an async generator

    monkeypatch.setattr("framework.agents.agent.Agent._do", _fake_inner_do)

    @sub_agent(
        name="DrainTestSubAgent",
        progress_updates=(ProgressPhrase(phase="ignored", status="Stub overrides me"),),
        progress_update_interval_seconds=0.05,
        randomize_progress=False,
    )
    class DrainTestSubAgent(SubAgent):
        """Test sub-agent."""

    agent = DrainTestSubAgent()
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


async def test_sub_agent_do_no_progress_when_phrases_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without declared ``progress_updates`` the wrapper is a pure pass-through."""
    from framework.agents.sub_agent import SubAgent
    from framework.decorators import sub_agent
    from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext

    async def _fake_inner_do(self: SubAgent, message: str, context: ExecutionContext, **kwargs: Any):
        yield Event.end(
            call_id=context.call_id,
            result="quick",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    monkeypatch.setattr("framework.agents.agent.Agent._do", _fake_inner_do)

    @sub_agent(name="NoProgressSubAgent")
    class NoProgressSubAgent(SubAgent):
        """Test sub-agent."""

    agent = NoProgressSubAgent()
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
