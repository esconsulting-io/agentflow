"""What a reader of a tool-dispatch trace must be able to conclude.

``dispatch_tool_calls`` is the largest single span in an agent turn and, on
``main``, nothing inside the executor opens a phase under it — the span reports
only that it was expensive. These tests pin the conclusions the instrumentation
has to support, not the shape of the event payload:

* the real tool/sub-agent execution row owns the runtime, without a redundant
  wrapper phase that creates a false untraced gap;
* failures and cancellation remain visible on the real tool call;
* genuinely concurrent tools still overlap;
* the serial head (assignment recheck) and serial tail (history management,
  including summarisation) are attributed, so "not in any tool" is visible;
* spans that measure nothing are not recorded at all;
* turning the instrumentation on does not change what the dispatch does.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.conversation_memory import HistoryBudgetExceeded, MemoryConfig
from framework.agents.message_seq import SEQ_KEY
import framework.agents.tool_executor as tool_executor_module
from framework.agents.tool_executor import ToolExecutor
from framework.cancellation import OperationCancelled
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_execution_row_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise dispatch, not persistence; their conversations do not exist in any database."""
    monkeypatch.setattr(tool_executor_module.ExecutionService, "start_execution_part", AsyncMock())
    monkeypatch.setattr(tool_executor_module, "enqueue_outbox", AsyncMock(return_value="outbox_1"))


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

    def get_locked_arguments(self, _name: str) -> dict:
        return {}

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


# --- Tests ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_does_not_add_a_redundant_wrapper_around_each_tool():
    """The execution row itself must cover the tool's runtime.

    A wrapper phase around the same coroutine is a false parent: the persisted
    tool row is its sibling, so the waterfall renders the whole tool runtime as
    an untraced gap inside the wrapper.
    """
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta"), _ok_tool("gamma")], memory)
    context = _make_context()
    context.verbose = True
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b"), _tool_call("gamma", "call_c")]

    events = await _drain(executor, calls, context)

    assert {event.call_id for event in events if event.type == EventType.END} >= {"call_a", "call_b", "call_c"}
    assert _phase_ends(events, "dispatch_tool") == []


@pytest.mark.asyncio
async def test_failing_tool_still_emits_its_terminal_error_without_a_wrapper():
    """Failures remain visible on the real tool call after wrapper removal."""
    memory = _PassthroughMemoryManager()
    executor = _make_executor(
        [_ok_tool("alpha"), _failing_tool("beta", error_type="UpstreamTimeout", error_message="beta upstream died")],
        memory,
    )
    context = _make_context()
    context.verbose = True
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    events = await _drain(executor, calls, context)

    beta_error = next(event for event in events if event.type == EventType.ERROR and event.call_id == "call_b")
    assert beta_error.content["error_type"] == "UpstreamTimeout"
    assert "beta upstream died" in beta_error.content["error_message"]
    assert _phase_ends(events, "dispatch_tool") == []


@pytest.mark.asyncio
async def test_concurrent_tools_still_run_concurrently_without_wrapper_phases():
    """Two gated tools must both enter before either is released."""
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

    assert both_entered.is_set()
    assert _phase_ends(events, "dispatch_tool") == []


@pytest.mark.asyncio
async def test_cancelled_dispatch_still_emits_the_tool_terminal_event():
    """A cancel mid-batch must not leave the real tool call open forever."""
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

    assert any(event.call_id == "call_a" and event.type in (EventType.END, EventType.ERROR) for event in events)
    assert _phase_ends(events, "dispatch_tool") == []


@pytest.mark.asyncio
async def test_dispatch_finalize_phase_closes_when_the_stream_is_closed(monkeypatch):
    """Generator shutdown must not strand the phase opened by the last tool."""
    persisted: list[Event] = []
    monkeypatch.setattr(
        tool_executor_module,
        "queue_trace_phase_persistence",
        lambda _context, event: persisted.append(event),
    )
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha")], memory)
    context = _make_context()
    context.persist_trace_phases = True
    stream = executor.execute(
        tool_calls=[_tool_call("alpha", "call_a")],
        context=context,
        params=LLMCallOverrides(),
        trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
    )

    try:
        while True:
            event = await anext(stream)
            if event.type == EventType.START and _phase_name(event) == "finalize_tool_dispatch":
                break
    finally:
        await stream.aclose()

    finalize_ends = _phase_ends(persisted, "finalize_tool_dispatch")
    assert len(finalize_ends) == 1
    assert finalize_ends[0].content["success"] is False
    assert finalize_ends[0].content["error_type"] == "GeneratorExit"


@pytest.mark.asyncio
async def test_tool_task_phase_marks_finalize_failure(monkeypatch):
    """A failed completion bookkeeping step must not report a green task span."""
    original_start = tool_executor_module.TracePhase.start

    def _start(context, name, label, **kwargs):
        if name == "finalize_tool_dispatch":
            raise RuntimeError("dispatch finalization failed")
        return original_start(context, name, label, **kwargs)

    monkeypatch.setattr(tool_executor_module.TracePhase, "start", staticmethod(_start))
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha")], memory)
    context = _make_context()
    stream = executor.execute(
        tool_calls=[_tool_call("alpha", "call_a")],
        context=context,
        params=LLMCallOverrides(),
        trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
    )
    events: list[Event] = []

    try:
        while True:
            event = await anext(stream)
            events.append(event)
            if event.type == EventType.END and _phase_name(event) == "run_tool_task":
                break
    finally:
        await stream.aclose()

    task_ends = _phase_ends(events, "run_tool_task")
    assert len(task_ends) == 1
    assert task_ends[0].content["success"] is False
    assert task_ends[0].content["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_tool_result_finalize_phase_closes_on_cancellation(monkeypatch):
    """Cancellation during awaited result cleanup must still close its phase."""
    entered_cache = asyncio.Event()
    persisted: list[Event] = []

    async def _blocked_cache(*_args, **_kwargs):
        entered_cache.set()
        await asyncio.Event().wait()

    def _record_persisted(_context, event):
        persisted.append(event)

    tool = _ok_tool("alpha")
    tool.cache = "always"
    monkeypatch.setattr(tool_executor_module, "cache_large_result", _blocked_cache)
    monkeypatch.setattr(tool_executor_module, "queue_trace_phase_persistence", _record_persisted)
    executor = _make_executor([tool], _PassthroughMemoryManager())
    context = _make_context()
    context.conversation_id = None
    context.persist_trace_phases = True
    batch = tool_executor_module._ToolCallBatch(
        context=context,
        event_queue=asyncio.Queue(maxsize=200),
        tool_results={},
        tool_request_part_seqs={},
        tool_response_part_seqs={},
        history_cutoff_seq=context.seq_counter,
        completed_count=0,
        expected_tools=1,
        params=LLMCallOverrides(),
        mcp_use_user_credential=False,
        request_context=None,
        turn_reasoning_items=None,
        turn_reasoning_anchor_call_id=None,
        trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
    )
    task = asyncio.create_task(executor._run_single_tool(_tool_call("alpha", "call_a"), batch))

    await asyncio.wait_for(entered_cache.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    finalize_ends = _phase_ends(persisted, "finalize_tool_result")
    assert len(finalize_ends) == 1
    assert finalize_ends[0].content["success"] is False
    assert finalize_ends[0].content["error_type"] == "CancelledError"


@pytest.mark.asyncio
async def test_result_cache_phase_closes_on_cancellation(monkeypatch):
    entered_cache = asyncio.Event()
    persisted: list[Event] = []

    async def _blocked_cache(*_args, **_kwargs):
        entered_cache.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tool_executor_module, "cache_large_result", _blocked_cache)
    monkeypatch.setattr(
        tool_executor_module, "queue_trace_phase_persistence", lambda _context, event: persisted.append(event)
    )
    context = _make_context(conversation_id=None)
    context.persist_trace_phases = True
    task = asyncio.create_task(
        tool_executor_module._cache_tool_result(
            {"value": "result"},
            tool_name="alpha",
            tool_call_id="call_a",
            conversation_id=None,
            mode="always",
            context=context,
            event_queue=asyncio.Queue(),
            parent_call_id=DISPATCH_PARENT_CALL_ID,
        )
    )

    await asyncio.wait_for(entered_cache.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cache_ends = _phase_ends(persisted, "result_cache")
    assert len(cache_ends) == 1
    assert cache_ends[0].content["success"] is False
    assert cache_ends[0].content["error_type"] == "CancelledError"


@pytest.mark.asyncio
async def test_result_cache_phase_closes_on_generator_exit(monkeypatch):
    persisted: list[Event] = []

    async def _generator_exit(*_args, **_kwargs):
        raise GeneratorExit

    monkeypatch.setattr(tool_executor_module, "cache_large_result", _generator_exit)
    monkeypatch.setattr(
        tool_executor_module, "queue_trace_phase_persistence", lambda _context, event: persisted.append(event)
    )
    context = _make_context(conversation_id=None)
    context.persist_trace_phases = True

    with pytest.raises(GeneratorExit):
        await tool_executor_module._cache_tool_result(
            {"value": "result"},
            tool_name="alpha",
            tool_call_id="call_a",
            conversation_id=None,
            mode="always",
            context=context,
            event_queue=asyncio.Queue(),
            parent_call_id=DISPATCH_PARENT_CALL_ID,
        )

    cache_ends = _phase_ends(persisted, "result_cache")
    assert len(cache_ends) == 1
    assert cache_ends[0].content["success"] is False
    assert cache_ends[0].content["error_type"] == "GeneratorExit"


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


async def _reserve_tool_seq_block(_conversation_id: str) -> tuple[int, int]:
    return 1_000_000, 1_000_000 + 65536


@pytest.mark.asyncio
async def test_cancelled_tool_wait_closes_its_slot_phase(monkeypatch):
    """Cancellation while queued must not erase the time spent waiting."""
    # A persisting tool context reserves its own seq block before it runs.
    monkeypatch.setattr(tool_executor_module, "reserve_owned_seq_block", _reserve_tool_seq_block)
    monkeypatch.setattr(tool_executor_module, "MAX_CONCURRENT_TOOLS", 1)
    monkeypatch.setattr(tool_executor_module, "queue_trace_phase_persistence", lambda *_args: None)

    real_await_with_cancellation = tool_executor_module.await_with_cancellation

    async def _force_cancel_slot_wait(awaitable, *, cancellation_token, call_id, timeout=None):
        # The assertion below is specifically for the hard task-cancel path.
        # Make the queued acquire deterministic; the following test owns the
        # separate cooperative OperationCancelled path.
        if getattr(awaitable, "__qualname__", "") == "Semaphore.acquire":
            awaitable.close()
            raise asyncio.CancelledError
        return await real_await_with_cancellation(
            awaitable,
            cancellation_token=cancellation_token,
            call_id=call_id,
            timeout=timeout,
        )

    monkeypatch.setattr(tool_executor_module, "await_with_cancellation", _force_cancel_slot_wait)
    first_entered = asyncio.Event()
    never_release = asyncio.Event()
    memory = _PassthroughMemoryManager()
    executor = _make_executor(
        [
            _gated_tool("alpha", entered=first_entered, release=never_release),
            _ok_tool("beta"),
        ],
        memory,
    )
    context = _make_context()
    context.persist_trace_phases = True
    context.cancellation_token = asyncio.Event()
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    async def _collect() -> list[Event]:
        return [
            event
            async for event in executor.execute(
                tool_calls=calls,
                context=context,
                params=LLMCallOverrides(),
                trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
            )
        ]

    collect_task = asyncio.create_task(_collect())
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    await asyncio.sleep(0)
    context.cancellation_token.set()
    events = await asyncio.wait_for(collect_task, timeout=5)

    waits = _phase_ends(events, "wait_for_tool_slot")
    assert len(waits) == 1
    assert waits[0].content["success"] is False
    # A hard task cancel from the queued acquire is reported as itself.
    assert waits[0].content["error_type"] == "CancelledError"


@pytest.mark.asyncio
async def test_cooperatively_cancelled_slot_wait_reports_its_own_error_type(monkeypatch):
    """The span names the exception that ended the wait, with no rename.

    Two different things can end a queued tool's wait: a hard
    ``asyncio.CancelledError`` from the abort drain, and a cooperative
    ``OperationCancelled`` raised by ``await_with_cancellation`` when the
    request's cancellation token is set. Which one wins is a race, and they
    mean different things to whoever reads the trace, so the span must not
    report one as the other.
    """
    # A persisting tool context reserves its own seq block before it runs.
    monkeypatch.setattr(tool_executor_module, "reserve_owned_seq_block", _reserve_tool_seq_block)
    monkeypatch.setattr(tool_executor_module, "MAX_CONCURRENT_TOOLS", 1)
    monkeypatch.setattr(tool_executor_module, "queue_trace_phase_persistence", lambda *_args: None)

    real_await_with_cancellation = tool_executor_module.await_with_cancellation

    async def _cancel_only_the_slot_wait(awaitable, *, cancellation_token, call_id, timeout=None):
        # Only the queued-slot acquire takes the cooperative path here; the
        # runner start uses the same helper and must keep working.
        if getattr(awaitable, "__qualname__", "") != "Semaphore.acquire":
            return await real_await_with_cancellation(
                awaitable, cancellation_token=cancellation_token, call_id=call_id, timeout=timeout
            )
        awaitable.close()
        raise OperationCancelled(call_id)

    monkeypatch.setattr(tool_executor_module, "await_with_cancellation", _cancel_only_the_slot_wait)

    first_entered = asyncio.Event()
    never_release = asyncio.Event()
    memory = _PassthroughMemoryManager()
    executor = _make_executor(
        [
            _gated_tool("alpha", entered=first_entered, release=never_release),
            _ok_tool("beta"),
        ],
        memory,
    )
    context = _make_context()
    context.persist_trace_phases = True
    calls = [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")]

    async def _collect() -> list[Event]:
        return [
            event
            async for event in executor.execute(
                tool_calls=calls,
                context=context,
                params=LLMCallOverrides(),
                trace_parent_call_id=DISPATCH_PARENT_CALL_ID,
            )
        ]

    collect_task = asyncio.create_task(_collect())
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    never_release.set()
    events = await asyncio.wait_for(collect_task, timeout=10)

    waits = _phase_ends(events, "wait_for_tool_slot")
    assert len(waits) == 1
    assert waits[0].content["success"] is False
    assert waits[0].content["error_type"] == "OperationCancelled"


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

    async def _fake_require_active_agent_tools(
        _db, agent_id, names, _fingerprints, *, session=None, runtime_fingerprints=None
    ) -> None:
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
    rebuild = _phase_ends(events, "rebuild_tool_result_history")
    assert len(rebuild) == 1
    assert rebuild[0].parent_call_id == DISPATCH_PARENT_CALL_ID
    assert rebuild[0].content["result"]["tool_result_count"] == 1
    finalize = _phase_ends(events, "finalize_tool_dispatch")
    assert len(finalize) == 1
    assert finalize[0].parent_call_id == DISPATCH_PARENT_CALL_ID
    tool_task = _phase_ends(events, "run_tool_task")
    assert len(tool_task) == 1
    assert tool_task[0].parent_call_id == DISPATCH_PARENT_CALL_ID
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
async def test_dispatch_child_phases_are_emitted_for_the_owning_run():
    """The owning executable receives only phases with concrete owners."""
    memory = _PassthroughMemoryManager()
    executor = _make_executor([_ok_tool("alpha"), _ok_tool("beta")], memory)
    context = _make_context()
    context.persist_trace_phases = True

    events = await _drain(executor, [_tool_call("alpha", "call_a"), _tool_call("beta", "call_b")], context)

    assert _phase_ends(events, "dispatch_tool") == []
    assert {"manage_tool_turn_history", "finalize_tool_dispatch"} <= {
        _phase_name(e) for e in events if e.type == EventType.END and _is_phase(e)
    }


@pytest.mark.asyncio
async def test_dispatch_child_phase_marks_generator_close_failed():
    context = _make_context()
    phase_events: list[Event] = []

    async def _stream() -> AsyncIterator[None]:
        async with tool_executor_module._dispatch_child_phase(
            context=context,
            parent_call_id=DISPATCH_PARENT_CALL_ID,
            emit=phase_events.append,
            name="closed_child_phase",
            label="Closed child phase",
        ):
            yield None

    stream = _stream()
    await anext(stream)
    await stream.aclose()

    phase_ends = _phase_ends(phase_events, "closed_child_phase")
    assert len(phase_ends) == 1
    assert phase_ends[0].content["success"] is False
    assert phase_ends[0].content["error_type"] == "GeneratorExit"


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
    assert _phase_ends(events, "dispatch_tool") == []
    # The user-facing error event the endpoint turns into a 413 is unchanged.
    assert [
        e
        for e in events
        if e.type == EventType.ERROR and (e.content or {}).get("error_type") == "HistoryBudgetExceeded"
    ]
