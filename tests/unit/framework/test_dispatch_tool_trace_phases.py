"""What a reader of a tool-dispatch trace must be able to conclude.

``dispatch_tool_calls`` is the largest single span in an agent turn and, on
``main``, nothing inside the executor opens a phase under it — the span reports
only that it was expensive. These tests pin the conclusions the instrumentation
has to support, not the shape of the event payload:

* every dispatched tool is attributed to its own span, with its own identity;
* a tool that fails still has a span, and the span says it failed;
* a cancelled dispatch closes the spans of tools that were running;
* tools that genuinely overlap have overlapping spans, so a reader cannot add
  the children up and conclude the parent should have been the sum;
* the serial head (assignment recheck) and serial tail (history management,
  including summarisation) are attributed, so "not in any tool" is visible;
* spans that measure nothing are not recorded at all;
* turning the instrumentation on does not change what the dispatch does.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from datetime import datetime
import json
from typing import Any

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.conversation_memory import HistoryBudgetExceeded, MemoryConfig
from framework.agents.message_seq import SEQ_KEY
import framework.agents.tool_executor as tool_executor_module
from framework.agents.tool_executor import ToolExecutor
from framework.agents.trace_phases import TRACE_PHASE_ROLE
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit

DISPATCH_PARENT_CALL_ID = "agent_trace:phase:7:dispatch_tool_calls"


# --- Test doubles -----------------------------------------------------------


class _ScriptedTool:
    """A plain tool whose event stream is supplied per test."""

    role = ExecutionType.TOOL
    auth = None
    supports_async = False
    cache = "never"
    approval_config = None
    timeout = None

    def __init__(self, name: str, behaviour: Callable[[str], AsyncIterator[Event]]) -> None:
        self.id = f"tool_{name}"
        self.name = name
        self._behaviour = behaviour

    def get_display_metadata(self) -> dict[str, Any]:
        return {}

    def run(self, **kwargs: Any) -> AsyncIterator[Event]:
        return self._behaviour(kwargs["call_id"])


class _ScriptedToolManager:
    def __init__(self, tools: list[_ScriptedTool]) -> None:
        self.agent_name = "TestAgent"
        self._tools = {tool.name: tool for tool in tools}

    def get_tool(self, name: str) -> _ScriptedTool | None:
        return self._tools.get(name)

    def resolve_tool_name(self, name: str) -> str:
        return name

    def has_approval_override(self, _name: str) -> bool:
        return False

    def has_execution_timeout_override(self, _name: str) -> bool:
        return False


class _PassthroughMemoryManager:
    """Records the tracing arguments the executor hands to history management."""

    def __init__(self) -> None:
        self.config = MemoryConfig()
        self.calls: list[dict[str, Any]] = []

    async def manage_conversation_history(
        self,
        history: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        return history


class _BudgetExceededMemoryManager(_PassthroughMemoryManager):
    """History management that exceeds the per-call token ceiling."""

    async def manage_conversation_history(
        self,
        history: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        raise HistoryBudgetExceeded(message_tokens=4096, budget_tokens=1024, model="openai/gpt-5.4")


def _ok_tool(name: str) -> _ScriptedTool:
    async def _events(call_id: str) -> AsyncIterator[Event]:
        yield Event.end(call_id=call_id, result={"tool": name})

    return _ScriptedTool(name, _events)


def _failing_tool(name: str, *, error_type: str, error_message: str) -> _ScriptedTool:
    async def _events(call_id: str) -> AsyncIterator[Event]:
        yield Event.error(call_id=call_id, error_message=error_message, error_type=error_type)

    return _ScriptedTool(name, _events)


def _gated_tool(name: str, *, entered: asyncio.Event, release: asyncio.Event) -> _ScriptedTool:
    """A tool that cannot finish until ``release`` is set, announcing entry."""

    async def _events(call_id: str) -> AsyncIterator[Event]:
        entered.set()
        await release.wait()
        yield Event.end(call_id=call_id, result={"tool": name})

    return _ScriptedTool(name, _events)


def _make_context(*, conversation_id: str | None = "conv_dispatch_trace") -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        parent_call_id=None,
        root_call_id="root_dispatch_trace",
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[
            {"role": "system", "content": "system", SEQ_KEY: 1},
            {"role": "user", "content": "u1", SEQ_KEY: 2},
        ],
    )


def _tool_call(name: str, call_id: str) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps({})}}


def _make_executor(
    tools: list[_ScriptedTool],
    memory: _PassthroughMemoryManager,
    *,
    agent_id: str | None = None,
) -> ToolExecutor:
    return ToolExecutor(
        tool_manager=_ScriptedToolManager(tools),  # type: ignore[arg-type]
        memory_manager=memory,  # type: ignore[arg-type]
        agent_name="TestAgent",
        agent_id=agent_id,
    )


async def _drain(
    executor: ToolExecutor,
    tool_calls: list[dict[str, Any]],
    context: ExecutionContext,
    *,
    trace_parent_call_id: str | None = DISPATCH_PARENT_CALL_ID,
) -> list[Event]:
    events: list[Event] = []
    async for event in executor.execute(
        tool_calls=tool_calls,
        context=context,
        params=LLMCallOverrides(),
        trace_parent_call_id=trace_parent_call_id,
    ):
        events.append(event)
    return events


# --- Readers of the emitted trace ------------------------------------------


def _is_phase(event: Event) -> bool:
    additional = (event.metadata.additional_data or {}) if event.metadata else {}
    return additional.get("trace_phase") is True


def _phase_name(event: Event) -> str | None:
    additional = (event.metadata.additional_data or {}) if event.metadata else {}
    name = additional.get("phase_name")
    return name if isinstance(name, str) else None


def _phase_ends(events: list[Event], name: str) -> list[Event]:
    return [e for e in events if e.type == EventType.END and _is_phase(e) and _phase_name(e) == name]


def _phase_starts(events: list[Event], name: str) -> list[Event]:
    return [e for e in events if e.type == EventType.START and _is_phase(e) and _phase_name(e) == name]


def _span_window(end_event: Event) -> tuple[datetime, datetime]:
    """The interval a reader would draw for this span."""
    assert isinstance(end_event.content, dict)
    started_at = datetime.fromisoformat(end_event.content["started_at"])
    assert isinstance(end_event.timestamp, datetime)
    return started_at, end_event.timestamp


# --- Tests ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_dispatched_tool_gets_its_own_attributed_span():
    """Three tools dispatched together produce three distinguishable spans.

    Kills: dropping the per-tool span, and attributing the whole batch to the
    first tool (a single span, or three spans sharing one identity, both fail).
    """
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta"), _ok_tool("gamma")], memory)
    context = _make_context()
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b"), _tool_call("gamma", "call_c")]

    events = await _drain(executor, calls, context)

    ends = _phase_ends(events, "dispatch_tool")
    assert len(ends) == 3, "each dispatched tool must be attributed to its own span"
    assert {e.content["input"]["tool_name"] for e in ends} == {"alpha", "beta", "gamma"}
    assert {e.content["input"]["tool_call_id"] for e in ends} == {"call_a", "call_b", "call_c"}
    assert len({e.call_id for e in ends}) == 3, "spans must not share a call_id"
    assert {e.parent_call_id for e in ends} == {DISPATCH_PARENT_CALL_ID}, (
        "spans must hang off the dispatch phase, which is what the trace query counts as children"
    )
    # A start/end pair per span, so no span is left open in the stream.
    assert len(_phase_starts(events, "dispatch_tool")) == 3
    # Instrumentation is not a substitute for the work: the tools still ran.
    assert all(e.content["success"] is True for e in ends)


@pytest.mark.asyncio
async def test_failing_tool_still_records_a_span_that_says_it_failed():
    """Kills: recording spans only on success, so failed turns explain nothing."""
    memory = _PassthroughMemoryManager()
    executor = _make_executor(
        [_ok_tool("alpha"), _failing_tool("beta", error_type="UpstreamTimeout", error_message="beta upstream died")],
        memory,
    )
    context = _make_context()
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    events = await _drain(executor, calls, context)

    ends = {e.content["input"]["tool_name"]: e for e in _phase_ends(events, "dispatch_tool")}
    assert set(ends) == {"alpha", "beta"}, "a failing tool must not lose its span"
    assert ends["alpha"].content["success"] is True
    assert ends["beta"].content["success"] is False
    assert ends["beta"].content["error_type"] == "UpstreamTimeout"
    assert "beta upstream died" in ends["beta"].content["error_message"]


@pytest.mark.asyncio
async def test_concurrent_tools_do_not_present_as_sequential():
    """Two tools that provably overlap must have overlapping spans.

    ``beta`` cannot finish until ``alpha`` has entered, so if the spans were
    serialised the dispatch could not complete at all. On top of that liveness
    proof, the recorded windows are asserted to overlap: a reader must not be
    able to add the two children together and conclude the parent should have
    been their sum.
    """
    alpha_entered = asyncio.Event()
    beta_entered = asyncio.Event()
    both_entered = asyncio.Event()

    async def _wait_for_both() -> None:
        await alpha_entered.wait()
        await beta_entered.wait()
        both_entered.set()

    memory = _PassthroughMemoryManager()
    executor = _make_executor(
        [
            _gated_tool("alpha", entered=alpha_entered, release=both_entered),
            _gated_tool("beta", entered=beta_entered, release=both_entered),
        ],
        memory,
    )
    context = _make_context()
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    watcher = asyncio.ensure_future(_wait_for_both())
    try:
        events = await asyncio.wait_for(_drain(executor, calls, context), timeout=10)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    windows = {e.content["input"]["tool_name"]: _span_window(e) for e in _phase_ends(events, "dispatch_tool")}
    assert set(windows) == {"alpha", "beta"}
    (alpha_start, alpha_end), (beta_start, beta_end) = windows["alpha"], windows["beta"]
    assert alpha_start < beta_end and beta_start < alpha_end, (
        "spans for tools that ran at the same time must overlap, not queue up"
    )


@pytest.mark.asyncio
async def test_cancelled_dispatch_closes_the_spans_of_running_tools():
    """A cancel mid-batch must not leave a running tool's span open forever."""
    entered = asyncio.Event()
    never = asyncio.Event()
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_gated_tool("alpha", entered=entered, release=never)], memory)
    context = _make_context()
    context.cancellation_token = asyncio.Event()
    calls = [_tool_call("alpha", "call_a")]

    events: list[Event] = []

    async def _consume() -> None:
        async for event in executor.execute(
            tool_calls=calls,
            context=context,
            params=LLMCallOverrides(),
            trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
        ):
            events.append(event)

    consumer = asyncio.ensure_future(_consume())
    await asyncio.wait_for(entered.wait(), timeout=5)
    context.cancellation_token.set()
    await asyncio.wait_for(consumer, timeout=15)

    ends = _phase_ends(events, "dispatch_tool")
    assert len(ends) == 1, "a tool that was running when the dispatch was cancelled must still record its span"
    assert ends[0].content["input"]["tool_name"] == "alpha"
    assert ends[0].content["success"] is False, "a stopped tool must not be drawn as a green completed span"
    assert ends[0].content["error_type"] == "OperationCancelled"


@pytest.mark.asyncio
async def test_slot_wait_is_recorded_only_when_the_batch_is_actually_throttled(monkeypatch):
    """A span that would measure nothing is not recorded.

    With the concurrency cap above the batch size no tool waits, so no
    ``wait_for_tool_slot`` row is written. With the cap at one, the second tool
    provably queues and the wait is attributed instead of being folded into the
    tool's own runtime.
    """
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta")], memory)
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    unthrottled = await _drain(executor, calls, _make_context())
    assert _phase_ends(unthrottled, "wait_for_tool_slot") == []

    monkeypatch.setattr(tool_executor_module, "MAX_CONCURRENT_TOOLS", 1)
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta")], memory)
    throttled = await _drain(executor, calls, _make_context())

    waits = _phase_ends(throttled, "wait_for_tool_slot")
    assert len(waits) == 1, "exactly the tool that queued behind a sibling gets a wait span"
    assert waits[0].parent_call_id == DISPATCH_PARENT_CALL_ID
    assert waits[0].content["input"]["max_concurrent_tools"] == 1
    assert waits[0].content["input"]["batch_size"] == 2


@pytest.mark.asyncio
async def test_serial_head_and_tail_of_the_dispatch_are_attributed(monkeypatch):
    """The assignment recheck and the history pass are not tool time.

    Both run inside ``dispatch_tool_calls`` with no tool executing, so without
    spans their cost is indistinguishable from "the tools were slow".
    """
    recheck_calls: list[tuple[str, Any]] = []

    class _StubDatabase:
        pass

    async def _fake_get_database() -> Any:
        return _StubDatabase()

    @contextlib.asynccontextmanager
    async def _fake_session_scope(_db: Any, _session: Any) -> AsyncIterator[None]:
        yield None

    async def _fake_require_active_agent_tools(_db, agent_id, names, _fingerprints, *, session=None) -> None:
        recheck_calls.append((agent_id, sorted(names)))

    monkeypatch.setattr(tool_executor_module, "get_database", _fake_get_database)
    monkeypatch.setattr(tool_executor_module, "session_scope", _fake_session_scope)
    monkeypatch.setattr(tool_executor_module, "require_active_agent_tools", _fake_require_active_agent_tools)

    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha")], memory, agent_id="agent_1")
    context = _make_context()

    events = await _drain(executor, [_tool_call("alpha", "call_a")], context)

    assert recheck_calls == [("agent_1", ["alpha"])], "the recheck must still run exactly as before"
    head = _phase_ends(events, "authorize_tool_batch")
    assert len(head) == 1
    assert head[0].parent_call_id == DISPATCH_PARENT_CALL_ID
    assert head[0].content["input"]["tool_names"] == ["alpha"]

    tail = _phase_ends(events, "manage_tool_turn_history")
    assert len(tail) == 1
    assert tail[0].parent_call_id == DISPATCH_PARENT_CALL_ID
    # The memory manager's own phases (checkpoint load, summarisation, persist)
    # exist already; the tool turn simply never handed it a recorder. Nesting
    # them under the tail span is what makes summarisation visible.
    assert len(memory.calls) == 1
    assert memory.calls[0]["trace_recorder"] is not None
    assert memory.calls[0]["trace_parent_call_id"] == tail[0].call_id


@pytest.mark.asyncio
async def test_no_dispatch_parent_means_no_diagnostic_rows():
    """Direct callers that opened no dispatch phase pay no row cost."""
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha")], memory)
    context = _make_context()

    events = await _drain(executor, [_tool_call("alpha", "call_a")], context, trace_parent_call_id=None)

    assert [e for e in events if _is_phase(e)] == []
    assert memory.calls[0]["trace_recorder"] is None
    assert memory.calls[0]["trace_parent_call_id"] is None


@pytest.mark.asyncio
async def test_instrumentation_does_not_change_what_the_dispatch_does():
    """Same tool calls, with and without tracing: same results and same stream.

    Instrumentation that alters ordering, results, or history would be worse
    than no instrumentation, because the trace would describe a run that the
    untraced production path does not have.
    """

    async def _run(trace_parent: str | None) -> tuple[list[Event], list[dict[str, Any]]]:
        memory = _PassthroughMemoryManager()
        executor = _make_executor(
            [_ok_tool("alpha"), _failing_tool("beta", error_type="Boom", error_message="beta failed")],
            memory,
        )
        context = _make_context()
        events = await _drain(
            executor,
            [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")],
            context,
            trace_parent_call_id=trace_parent,
        )
        return [e for e in events if not _is_phase(e)], context.conversation_history

    traced_events, traced_history = await _run(DISPATCH_PARENT_CALL_ID)
    untraced_events, untraced_history = await _run(None)

    assert [(e.type, e.call_id) for e in traced_events] == [(e.type, e.call_id) for e in untraced_events]
    assert [(m.get("role"), m.get("tool_call_id"), m.get("content")) for m in traced_history] == [
        (m.get("role"), m.get("tool_call_id"), m.get("content")) for m in untraced_history
    ]


@pytest.mark.asyncio
async def test_dispatch_child_phases_are_persisted_as_trace_rows(monkeypatch):
    """The rows the finding queried for must actually be written.

    The trace is read from ``conversation_parts``, not from the live stream, so
    a span that only reaches the SSE stream leaves the dispatch phase looking
    just as childless as before.
    """
    persisted: list[Event] = []

    async def _fake_persist(_context: ExecutionContext, event: Event) -> None:
        persisted.append(event)

    monkeypatch.setattr(tool_executor_module, "persist_trace_phase_completion", _fake_persist)

    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta")], memory)
    context = _make_context()
    context.persist_trace_phases = True

    await _drain(executor, [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")], context)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    tool_rows = [e for e in persisted if _phase_name(e) == "dispatch_tool"]
    assert len(tool_rows) == 2
    assert all(e.type == EventType.END for e in persisted)
    assert all(e.parent_call_id == DISPATCH_PARENT_CALL_ID for e in tool_rows)
    assert all((e.metadata.additional_data or {}).get("role") == TRACE_PHASE_ROLE for e in tool_rows)
    assert {"manage_tool_turn_history"} <= {_phase_name(e) for e in persisted}


@pytest.mark.asyncio
async def test_history_budget_failure_marks_the_tail_span_failed():
    """A tail that blows the token budget must not be drawn as a green span.

    The ``except HistoryBudgetExceeded`` sits outside the span's context
    manager, so the exception passes through it before being handled. Catching
    it inside would report the failing tail as a success.
    """
    memory = _BudgetExceededMemoryManager()
    executor = _make_executor([_ok_tool("alpha")], memory)
    context = _make_context()

    events: list[Event] = []
    with pytest.raises(HistoryBudgetExceeded):
        async for event in executor.execute(
            tool_calls=[_tool_call("alpha", "call_a")],
            context=context,
            params=LLMCallOverrides(),
            trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
        ):
            events.append(event)

    tail = _phase_ends(events, "manage_tool_turn_history")
    assert len(tail) == 1, "the failing tail must still be emitted so a reader sees where the turn died"
    assert tail[0].content["success"] is False
    assert tail[0].content["error_type"] == "HistoryBudgetExceeded"
    # The tool itself finished; only the tail failed. Blaming the tool would
    # send a reader to the wrong place entirely.
    assert [e.content["success"] for e in _phase_ends(events, "dispatch_tool")] == [True]
    # The user-facing error event the endpoint turns into a 413 is unchanged.
    assert [
        e
        for e in events
        if e.type == EventType.ERROR and (e.content or {}).get("error_type") == "HistoryBudgetExceeded"
    ]
