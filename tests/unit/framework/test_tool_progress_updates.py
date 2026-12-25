"""Tests for declarative ``progress_updates`` on the ``@tool`` decorator."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from agentflow_core.tools.runtime_context import build_tool_runtime_context

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _fast_progress_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agentflow_core.tools.progress.PROGRESS_UPDATE_INTERVAL_SECONDS", 0.05)


def _is_progress(event: Any) -> bool:
    return isinstance(event.content, dict) and event.content.get("type") == "tool_progress"


async def test_tool_decorator_normalizes_progress_phrases() -> None:
    """Decorator accepts ProgressPhrase and (phase, status) tuple entries."""
    from agentflow_core import tool
    from agentflow_core.artifacts import ProgressPhrase

    @tool(
        name="_test_tool_phrases",
        progress_updates=(
            ProgressPhrase(phase="a", status="alpha"),
            ("b", "beta"),
        ),
    )
    async def _tool() -> str:
        """Fixture tool."""
        return "ok"

    tool_instance = _tool.get()
    assert len(tool_instance.progress_updates) == 2
    assert tool_instance.progress_updates[0].phase == "a"
    assert tool_instance.progress_updates[1].status == "beta"


async def test_tool_decorator_rejects_invalid_progress_phrase() -> None:
    """Empty phase or status raises at decoration time."""
    from agentflow_core import tool

    with pytest.raises(ValueError, match="non-empty phase and status"):

        @tool(
            name="_test_tool_invalid_phrase",
            progress_updates=(("", "empty-phase"),),
        )
        async def _bad() -> str:
            """Fixture bad."""
            return "x"


async def test_decorator_rejects_nontext_progress_before_registration() -> None:
    from agentflow_core import tool
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.decorators.exceptions import InvalidDefinitionError

    with pytest.raises(InvalidDefinitionError, match="string phase and status"):

        @tool(name="_invalid_progress_status", progress_updates=(ProgressPhrase(phase="build", status=17),))
        def invalid_progress() -> str:
            """Unreachable because the UI cannot render a numeric status label."""
            return "done"


async def test_declarative_progress_emitter_sequential_walk() -> None:
    """The emitter walks index 0 → N then clamps at the last entry."""
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.tools.progress import DeclarativeProgressEmitter

    emitter = DeclarativeProgressEmitter(
        [
            ProgressPhrase(phase="a", status="one"),
            ProgressPhrase(phase="b", status="two"),
            ProgressPhrase(phase="c", status="three"),
        ]
    )
    emitter.start()
    try:
        out: list[tuple[str, str]] = []
        for _ in range(5):
            payload = await asyncio.wait_for(emitter.queue.get(), timeout=1.0)
            out.append((payload.phase, payload.status))
    finally:
        await emitter.stop()

    # Index 0 emitted immediately at start; subsequent ticks advance and clamp.
    assert out[0] == ("a", "one")
    assert out[1] == ("b", "two")
    assert out[2] == ("c", "three")
    # Clamp at the last entry rather than wrapping.
    assert out[3] == ("c", "three")
    assert out[4] == ("c", "three")


async def test_declarative_progress_emitter_single_phrase_is_stable() -> None:
    """A single declared phrase keeps emitting itself forever."""
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.tools.progress import DeclarativeProgressEmitter

    emitter = DeclarativeProgressEmitter([ProgressPhrase(phase="only", status="only one")])
    emitter.start()
    try:
        out: list[str] = []
        for _ in range(3):
            payload = await asyncio.wait_for(emitter.queue.get(), timeout=1.0)
            out.append(payload.status)
    finally:
        await emitter.stop()

    assert out == ["only one", "only one", "only one"]


async def test_tool_do_emits_declared_progress_events() -> None:
    """``Tool._do`` yields one live-stream ``Event.delta`` per advanced phrase."""
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.tool import Tool

    started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def _slow_body() -> str:
        started.set()
        await allow_finish.wait()
        return "done"

    tool_instance = Tool(
        name="_test_tool_emit",
        description="emit test",
        func=_slow_body,
        secure_execution=False,
        progress_updates=(
            ProgressPhrase(phase="a", status="alpha"),
            ProgressPhrase(phase="b", status="beta"),
        ),
    )

    collected: list[Any] = []
    progress_seen = asyncio.Event()

    async def _drain() -> None:
        async for event in tool_instance.run(
            runtime=build_tool_runtime_context(call_id="call-1"),
            input="{}",
            call_id="call-1",
            stream=True,
            verbose=True,
        ):
            collected.append(event)
            if _is_progress(event):
                progress_seen.set()

    drain_task = asyncio.create_task(_drain())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    # Finish only once the emitter has delivered a progress event mid-body.
    await progress_seen.wait()
    allow_finish.set()
    await asyncio.wait_for(drain_task, timeout=2.0)

    progress_events = [
        e
        for e in collected
        if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
    ]
    assert progress_events, "expected at least one ToolProgress delta from declared rotation"
    phases = [e.content["phase"] for e in progress_events]
    # First entry should be at index 0.
    assert phases[0] == "a"


async def test_tool_do_skips_progress_when_no_phrases_declared() -> None:
    """A tool without ``progress_updates`` produces no ToolProgress deltas."""
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.tool import Tool

    async def _fast_body() -> str:
        return "fast"

    tool_instance = Tool(
        name="_test_tool_no_progress",
        description="no progress",
        func=_fast_body,
        secure_execution=False,
    )

    collected: list[Any] = []
    async for event in tool_instance.run(
        runtime=build_tool_runtime_context(call_id="call-x"), input="{}", call_id="call-x", stream=True, verbose=True
    ):
        collected.append(event)

    progress_events = [
        e
        for e in collected
        if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
    ]
    assert progress_events == []


async def test_async_generator_tool_emits_full_progress_rotation() -> None:
    """Async-generator tools keep advancing through declared phrases.

    Regression for the bug where ``Tool._do`` started the emitter, awaited
    ``_execute_with_retry`` (which returned the async-generator object
    synchronously, before the body had done any real work), then stopped the
    emitter before any of the body's actual yields ran inside
    ``_emit_result_events``. The fix moves the emitter lifecycle to wrap the
    full result-consumption path so async-generator tools see the rotation
    advance just like coroutine tools.
    """
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.progress import ToolResultDelta
    from agentflow_core.tools.tool import Tool

    async def _async_gen_body():
        # ~0.4s of work, yielding partial result deltas (which the framework
        # forwards as live-stream chunks). The declarative rotation runs in
        # parallel; the emitter ticks past phase 0 should land before the
        # generator exhausts.
        for _ in range(8):
            await asyncio.sleep(0.05)
            yield ToolResultDelta(text="chunk")
        yield {"status": "done"}

    tool_instance = Tool(
        name="_test_async_gen_progress",
        description="async-gen progress",
        func=_async_gen_body,
        secure_execution=False,
        progress_updates=(
            ProgressPhrase(phase="a", status="alpha"),
            ProgressPhrase(phase="b", status="beta"),
            ProgressPhrase(phase="c", status="gamma"),
        ),
    )

    collected: list[Any] = []
    async for event in tool_instance.run(
        runtime=build_tool_runtime_context(call_id="call-1"), input="{}", call_id="call-1", stream=True, verbose=True
    ):
        collected.append(event)

    progress_events = [
        e
        for e in collected
        if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
    ]
    phases = [e.content["phase"] for e in progress_events]
    assert len(progress_events) >= 3, (
        f"expected the rotation to advance past phase 0; got {len(progress_events)} events with phases={phases}"
    )
    assert phases[0] == "a"
    assert "b" in phases or "c" in phases, f"rotation never advanced to a later phase; only saw {sorted(set(phases))}"


async def test_external_cancellation_cleans_up_execute_task() -> None:
    """External cancellation cancels the inner ``_execute_with_retry`` task.

    Regression for the bug where ``asyncio.CancelledError`` (a
    ``BaseException``, not an ``Exception``) propagating out of
    ``Tool._do`` would skip every typed ``except`` block and land in a
    ``finally:`` that only stopped the emitter — leaving the retry task
    (and any sub-agent loops it spawned) running detached. The fix moves
    the inner-task cleanup into ``finally:`` so any propagating exception
    triggers cancellation.
    """
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.tools.tool import Tool

    blocker = asyncio.Event()
    body_completed = False

    async def _blocked_body() -> str:
        nonlocal body_completed
        await blocker.wait()  # never set
        body_completed = True
        return "should-not-finish"

    tool_instance = Tool(
        name="_test_cancel_cleanup",
        description="cancel cleanup",
        func=_blocked_body,
        secure_execution=False,
        progress_updates=(ProgressPhrase(phase="wait", status="Waiting..."),),
    )

    progress_seen = asyncio.Event()

    async def _runner() -> None:
        async for event in tool_instance.run(
            runtime=build_tool_runtime_context(call_id="call-cancel"), input="{}", call_id="call-cancel", stream=True
        ):
            if _is_progress(event):
                progress_seen.set()

    runner = asyncio.create_task(_runner())
    # Cancel once the tool has spun up its inner task and emitted a progress tick.
    await progress_seen.wait()
    runner.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await runner

    # Allow any in-flight cancellation propagation to settle.
    await asyncio.sleep(0.05)

    leaked = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and not task.done()
        and "_execute_with_retry" in (task.get_coro().__qualname__ or "")
    ]
    assert leaked == [], (
        "external cancellation leaked Tool._execute_with_retry tasks: "
        f"{[task.get_coro().__qualname__ for task in leaked]}"
    )
    assert body_completed is False, "body should not have run to completion after cancellation"


async def test_concurrent_tool_calls_have_isolated_progress_streams() -> None:
    """Two concurrent invocations of the same Tool instance must not contaminate each
    other's progress streams. Verifies the per-call result_holder/state-isolation property.
    """
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.models.executable import EventMetadata, EventType, ExecutionContext
    from agentflow_core.tools.progress import ToolResultDelta
    from agentflow_core.tools.tool import Tool

    release_a = asyncio.Event()
    release_b = asyncio.Event()

    async def _async_gen_body(label: str):
        # Yield a result delta carrying ``label`` so per-call output is
        # distinguishable, then await the call-specific release event so the
        # two invocations run concurrently long enough for the rotation to
        # advance past phase 0 in each stream.
        yield ToolResultDelta(text=f"chunk:{label}")
        release = release_a if label == "call-A" else release_b
        await release.wait()
        yield {"status": "done", "label": label}

    tool_instance = Tool(
        name="_test_concurrent_isolation",
        description="concurrent isolation",
        func=_async_gen_body,
        secure_execution=False,
        progress_updates=(
            ProgressPhrase(phase="a", status="alpha"),
            ProgressPhrase(phase="b", status="beta"),
            ProgressPhrase(phase="c", status="gamma"),
        ),
    )

    context_a = ExecutionContext(
        call_id="call-A",
        parent_call_id="parent-A",
        root_call_id="parent-A",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )
    context_b = ExecutionContext(
        call_id="call-B",
        parent_call_id="parent-B",
        root_call_id="parent-B",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )

    events_a: list[Any] = []
    events_b: list[Any] = []

    advanced = {"call-A": asyncio.Event(), "call-B": asyncio.Event()}

    async def _drain(context: ExecutionContext, sink: list[Any], label: str) -> None:
        runtime = build_tool_runtime_context(
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
        )
        async for event in tool_instance._do(input=f'{{"label": "{label}"}}', context=context, runtime=runtime):
            sink.append(event)
            if _is_progress(event) and event.content["phase"] in {"b", "c"}:
                advanced[label].set()

    task_a = asyncio.create_task(_drain(context_a, events_a, "call-A"))
    task_b = asyncio.create_task(_drain(context_b, events_b, "call-B"))

    # Release both calls only once each emitter has advanced past phase 0.
    await asyncio.gather(advanced["call-A"].wait(), advanced["call-B"].wait())
    release_a.set()
    release_b.set()
    await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2.0)

    def _progress_phases(events: list[Any]) -> list[str]:
        return [
            e.content["phase"]
            for e in events
            if e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("type") == "tool_progress"
        ]

    phases_a = _progress_phases(events_a)
    phases_b = _progress_phases(events_b)

    # Each stream advanced past phase 0 independently.
    assert len(phases_a) >= 2, f"call-A rotation did not advance: {phases_a}"
    assert len(phases_b) >= 2, f"call-B rotation did not advance: {phases_b}"
    assert phases_a[0] == "a" and phases_b[0] == "a"
    assert any(p in {"b", "c"} for p in phases_a), f"call-A never advanced past phase 0: {phases_a}"
    assert any(p in {"b", "c"} for p in phases_b), f"call-B never advanced past phase 0: {phases_b}"

    # Every event in each stream is tagged with that call's call_id — no cross-talk.
    assert all(e.call_id == "call-A" for e in events_a), (
        f"call-A stream contained foreign call_ids: {sorted({e.call_id for e in events_a})}"
    )
    assert all(e.call_id == "call-B" for e in events_b), (
        f"call-B stream contained foreign call_ids: {sorted({e.call_id for e in events_b})}"
    )

    # Result-delta payloads from each call carry that call's label, never the other's.
    def _result_delta_texts(events: list[Any]) -> list[str]:
        return [
            e.content.get("text")
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.content, dict)
            and e.content.get("type") == "tool_result_delta"
        ]

    texts_a = _result_delta_texts(events_a)
    texts_b = _result_delta_texts(events_b)
    assert "chunk:call-A" in texts_a and "chunk:call-B" not in texts_a, (
        f"call-A stream saw foreign result delta: {texts_a}"
    )
    assert "chunk:call-B" in texts_b and "chunk:call-A" not in texts_b, (
        f"call-B stream saw foreign result delta: {texts_b}"
    )


async def test_emitter_task_cancelled_when_tool_body_raises() -> None:
    """When the inner coroutine raises mid-execution, the progress emitter task must be
    cancelled in the finally block — no orphan tasks leaked.
    """
    from agentflow_core.artifacts import ProgressPhrase
    from agentflow_core.models.executable import EventMetadata, ExecutionContext
    from agentflow_core.tools.progress import ToolResultDelta
    from agentflow_core.tools.tool import Tool

    async def _raising_async_gen_body():
        yield ToolResultDelta(text="chunk")
        await asyncio.sleep(0)  # Let the emitter run before the body fails mid-execution.
        raise RuntimeError("boom")

    tool_instance = Tool(
        name="_test_emitter_cleanup_on_raise",
        description="emitter cleanup on raise",
        func=_raising_async_gen_body,
        secure_execution=False,
        progress_updates=(
            ProgressPhrase(phase="a", status="alpha"),
            ProgressPhrase(phase="b", status="beta"),
            ProgressPhrase(phase="c", status="gamma"),
        ),
    )

    context = ExecutionContext(
        call_id="call-raise",
        parent_call_id="parent-raise",
        root_call_id="parent-raise",
        stream=True,
        verbose=True,
        metadata=EventMetadata(),
    )

    with pytest.raises(RuntimeError, match="boom"):
        async for _event in tool_instance._do(
            input="{}",
            context=context,
            runtime=build_tool_runtime_context(
                call_id=context.call_id,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
            ),
        ):
            pass

    # Allow the cancellation triggered by the ``finally`` block to settle.
    await asyncio.sleep(0.05)

    leaked = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and not task.done()
        and "DeclarativeProgressEmitter._run" in (task.get_coro().__qualname__ or "")
    ]
    assert leaked == [], (
        "tool body raise leaked DeclarativeProgressEmitter._run tasks: "
        f"{[task.get_coro().__qualname__ for task in leaked]}"
    )
