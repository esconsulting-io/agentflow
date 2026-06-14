"""Unit tests for pure helpers and invariants in framework/agents/tool_executor.py.

These cover the low-level functions extracted from ``ToolExecutor.execute()``
plus the ``remap_history_seq_map`` invariant check. The helpers are pure /
dataclass-shaped, so they don't need the full tool dispatch scaffolding — a
plain ``ExecutionContext`` is enough.
"""

import asyncio
import logging

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.tool_executor import (
    ToolExecutor,
    _build_non_blocking_result,
    _emit_non_blocking_start,
    _is_well_formed_tool_call,
    _llm_facing_result,
    _normalize_background_status,
    _read_max_concurrent_tools_from_env,
    _record_background_task,
    _record_context_error,
    _ToolCallBatch,
    remap_history_seq_map,
)
from framework.models.enums import ExecutionType, MessageRole
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.tools.progress import TOOL_PROGRESS_CONTENT_TYPE

pytestmark = [pytest.mark.unit]


@pytest.fixture
def capture_framework_logs():
    """Capture WARNING-and-above records on the ``agent_framework`` logger.

    The project's ``EnhancedLogger`` sets ``propagate=False`` on its internal
    ``agent_framework`` logger to avoid double-emission through the root
    handler. That also means pytest's built-in ``caplog`` (which hooks the
    root logger) never sees those records. Attach a handler directly to the
    right logger for the duration of the test.
    """
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target = logging.getLogger("agent_framework")
    prior_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        target.removeHandler(handler)
        target.setLevel(prior_level)


# ---------------------------------------------------------------------------
# _read_max_concurrent_tools_from_env
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("10", 10),
        ("1", 1),
        ("-5", 1),
        ("0", 1),
        ("not-an-int", 10),
        ("", 10),
    ],
)
def test_read_max_concurrent_tools_from_env(monkeypatch, raw_value, expected):
    monkeypatch.setenv("AGENTFLOW_MAX_CONCURRENT_TOOLS", raw_value)
    assert _read_max_concurrent_tools_from_env() == expected


def test_read_max_concurrent_tools_from_env_uses_default_when_missing(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_MAX_CONCURRENT_TOOLS", raising=False)
    assert _read_max_concurrent_tools_from_env() == 10


# ---------------------------------------------------------------------------
# _normalize_background_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("running", "running"),
        ("queued", "queued"),
        ("completed", "completed"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
        # "processing" is folded into "running" so downstream logic has a single
        # in-flight label to match against.
        ("processing", "running"),
        # Falsy → default "running"
        ("", "running"),
        (None, "running"),
        (0, "running"),
    ],
)
def test_normalize_background_status(raw, expected):
    assert _normalize_background_status(raw) == expected


def test_normalize_background_status_coerces_non_strings():
    # Any truthy non-string is stringified, not crashed on.
    assert _normalize_background_status(42) == "42"


# ---------------------------------------------------------------------------
# _build_non_blocking_result
# ---------------------------------------------------------------------------


def test_build_non_blocking_result_shape():
    result = _build_non_blocking_result(status="queued", job_id="tool_abc", tool_call_id="call_123")
    assert result == {
        "status": "queued",
        "task_id": "tool_abc",
        "tool_call_id": "call_123",
        "mode": "non_blocking",
    }


def test_build_non_blocking_result_preserves_each_status():
    for status in ("queued", "running", "completed", "failed", "cancelled"):
        result = _build_non_blocking_result(status=status, job_id="j", tool_call_id="c")
        assert result["status"] == status
        assert result["mode"] == "non_blocking"


# ---------------------------------------------------------------------------
# _is_well_formed_tool_call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_call",
    [
        {"id": "call_1", "function": {"name": "search_web", "arguments": "{}"}},
        {"id": "call_1", "function": {"name": "search_web"}},
    ],
)
def test_is_well_formed_tool_call_accepts_complete_calls(tool_call):
    assert _is_well_formed_tool_call(tool_call) is True


@pytest.mark.parametrize(
    "tool_call",
    [
        {"id": "", "function": {"name": "search_web"}},
        {"id": "   ", "function": {"name": "search_web"}},
        {"id": None, "function": {"name": "search_web"}},
        {"function": {"name": "search_web"}},
        {"id": "call_1", "function": {"name": ""}},
        {"id": "call_1", "function": {"name": "   "}},
        {"id": "call_1", "function": {"name": None}},
        {"id": "call_1", "function": {}},
        {"id": "call_1", "function": None},
        {"id": "call_1"},
    ],
)
def test_is_well_formed_tool_call_rejects_malformed_calls(tool_call):
    assert _is_well_formed_tool_call(tool_call) is False


# ---------------------------------------------------------------------------
# _record_context_error
# ---------------------------------------------------------------------------


def _make_context(**overrides) -> ExecutionContext:
    defaults = {"call_id": "call_test"}
    defaults.update(overrides)
    return ExecutionContext(**defaults)


def test_record_context_error_creates_list_on_first_call():
    ctx = _make_context()
    _record_context_error(ctx, "op_a", ValueError("boom"))

    errors = ctx.get_custom_metrics()["persistence_errors"]
    assert errors == [{"op": "op_a", "error_type": "ValueError", "error_message": "boom"}]


def test_record_context_error_appends_across_calls():
    ctx = _make_context()
    _record_context_error(ctx, "op_a", ValueError("first"))
    _record_context_error(ctx, "op_b", RuntimeError("second"))

    errors = ctx.get_custom_metrics()["persistence_errors"]
    assert len(errors) == 2
    assert errors[0]["op"] == "op_a"
    assert errors[0]["error_type"] == "ValueError"
    assert errors[1]["op"] == "op_b"
    assert errors[1]["error_type"] == "RuntimeError"


def test_record_context_error_resets_non_list_existing_value():
    # If the metric was clobbered to a non-list value, recording must not raise.
    ctx = _make_context()
    ctx.add_custom_metric("persistence_errors", "not-a-list")

    _record_context_error(ctx, "op", ValueError("x"))

    errors = ctx.get_custom_metrics()["persistence_errors"]
    assert isinstance(errors, list)
    assert len(errors) == 1


# ---------------------------------------------------------------------------
# _record_background_task
# ---------------------------------------------------------------------------


def test_record_background_task_creates_and_appends():
    ctx = _make_context()
    payload_one = {"status": "queued", "task_id": "t1", "tool_call_id": "c1", "mode": "non_blocking"}
    payload_two = {"status": "running", "task_id": "t2", "tool_call_id": "c2", "mode": "non_blocking"}

    _record_background_task(ctx, payload_one, "send_email")
    _record_background_task(ctx, payload_two, "search_meetings")

    tasks = ctx.get_custom_metrics()["background_tasks"]
    assert tasks == [
        {
            "task_id": "t1",
            "tool_call_id": "c1",
            "tool_name": "send_email",
            "status": "queued",
            "mode": "non_blocking",
        },
        {
            "task_id": "t2",
            "tool_call_id": "c2",
            "tool_name": "search_meetings",
            "status": "running",
            "mode": "non_blocking",
        },
    ]


def test_record_background_task_missing_fields_become_none():
    ctx = _make_context()
    # Payload only supplies task_id; other fields default to None without raising.
    _record_background_task(ctx, {"task_id": "t1"}, "tool_x")

    entry = ctx.get_custom_metrics()["background_tasks"][0]
    assert entry == {
        "task_id": "t1",
        "tool_call_id": None,
        "tool_name": "tool_x",
        "status": None,
        "mode": None,
    }


def test_record_background_task_resets_non_list_existing_value():
    ctx = _make_context()
    ctx.add_custom_metric("background_tasks", {"not": "a list"})

    _record_background_task(ctx, {"task_id": "t1"}, "tool_x")

    assert isinstance(ctx.get_custom_metrics()["background_tasks"], list)
    assert len(ctx.get_custom_metrics()["background_tasks"]) == 1


# ---------------------------------------------------------------------------
# _emit_non_blocking_start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_non_blocking_start_enqueues_start_event():
    ctx = _make_context(call_id="parent_call", root_call_id="root_1")
    queue: asyncio.Queue = asyncio.Queue()

    await _emit_non_blocking_start(
        event_queue=queue,
        context=ctx,
        role="tool",
        tool_call_id="call_xyz",
        tool_name="send_email",
        tool_args={"to": "a@b.com"},
        display_metadata=None,
        execution_status="queued",
    )

    assert queue.qsize() == 1
    event = await queue.get()
    assert isinstance(event, Event)
    assert event.type == EventType.START
    assert event.call_id == "call_xyz"
    assert event.parent_call_id == "parent_call"
    assert event.root_call_id == "root_1"
    assert event.content["name"] == "send_email"
    assert event.content["input"] == {"to": "a@b.com"}
    # additional_data reflects non-blocking status
    assert event.metadata.additional_data == {"non_blocking": True, "execution_status": "queued"}
    # display_name falls back to tool_name when no display_metadata is supplied
    assert event.metadata.display_name == "send_email"


@pytest.mark.asyncio
async def test_emit_non_blocking_start_merges_display_metadata_and_extras():
    ctx = _make_context()
    queue: asyncio.Queue = asyncio.Queue()

    await _emit_non_blocking_start(
        event_queue=queue,
        context=ctx,
        role="sub_agent",
        tool_call_id="call_1",
        tool_name="MeetingsAgent",
        tool_args={"query": "tomorrow"},
        display_metadata={
            "icon": "calendar",
            "icon_color": "blue",
            "display_name": "Checking calendar",
            "content_type": "markdown",
            "show_in_panel": True,
        },
        execution_status="running",
        extra_additional_data={"require_approval": True},
    )

    event = await queue.get()
    assert event.metadata.icon == "calendar"
    assert event.metadata.icon_color == "blue"
    assert event.metadata.display_name == "Checking calendar"
    # content_type is normalized to "json" by Event.start regardless of input
    # (see framework/models/executable.py Event.start), so don't assert on it
    # here — this test proves the other display_metadata fields pass through.
    assert event.metadata.show_in_panel is True
    # extra_additional_data is merged, not replaced
    assert event.metadata.additional_data == {
        "non_blocking": True,
        "execution_status": "running",
        "require_approval": True,
    }


# ---------------------------------------------------------------------------
# remap_history_seq_map — identity-based remapping + invariant warning
# ---------------------------------------------------------------------------


def test_remap_returns_none_when_prior_seq_map_is_none():
    prior = [{"role": "user", "content": "hi"}]
    assert remap_history_seq_map(prior_history=prior, prior_seq_map=None, pruned_history=prior) is None


def test_remap_returns_empty_when_pruned_history_is_empty():
    # Empty prune is legitimate (everything filtered out); must not trip warning.
    prior = [{"role": "user", "content": "hi"}]
    result = remap_history_seq_map(prior_history=prior, prior_seq_map=[1], pruned_history=[])
    assert result == []


def test_remap_preserves_seqs_for_retained_messages():
    m_user = {"role": "user", "content": "hi"}
    m_asst = {"role": "assistant", "content": "hello"}
    m_tool = {"role": "tool", "content": "result"}
    prior = [m_user, m_asst, m_tool]
    prior_seqs = [1, 2, 3]

    # Prune drops the middle message; user + tool messages keep their seq.
    result = remap_history_seq_map(prior_history=prior, prior_seq_map=prior_seqs, pruned_history=[m_user, m_tool])
    assert result == [1, 3]


def test_remap_assigns_none_to_newly_appended_messages():
    m_user = {"role": "user", "content": "hi"}
    m_new = {"role": "user", "content": "follow-up"}  # distinct identity — not in prior
    prior = [m_user]

    result = remap_history_seq_map(prior_history=prior, prior_seq_map=[5], pruned_history=[m_user, m_new])
    assert result == [5, None]


def test_remap_handles_none_in_prior_seq_map():
    # Newly appended messages in prior_seq_map may still be None; remap should
    # preserve that None (not synthesize an integer).
    m1 = {"role": "user", "content": "a"}
    m2 = {"role": "assistant", "content": "b"}
    prior = [m1, m2]
    prior_seqs = [10, None]

    result = remap_history_seq_map(prior_history=prior, prior_seq_map=prior_seqs, pruned_history=[m1, m2])
    assert result == [10, None]


def test_remap_warns_when_identity_invariant_is_broken(capture_framework_logs):
    # Simulate the bug: caller deep-cloned history between snapshot and prune,
    # so pruned_history dicts have different ids than prior_history despite
    # identical content. Every remapped entry becomes None — remap must flag
    # this with a warning.
    prior = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    prior_seqs = [1, 2]
    pruned = [dict(m) for m in prior]  # different dict identities, same content

    result = remap_history_seq_map(prior_history=prior, prior_seq_map=prior_seqs, pruned_history=pruned)

    assert result == [None, None]
    assert any("Identity-based remap failed" in rec.getMessage() for rec in capture_framework_logs), (
        "Expected a warning when all seqs are lost despite prior_seq_map having integer entries"
    )


def test_remap_does_not_warn_when_prior_had_no_int_seqs(capture_framework_logs):
    # If the prior snapshot already had no integer seqs, losing them on remap
    # is not a contract break — suppress the warning so it stays meaningful.
    prior = [{"role": "user", "content": "a"}]
    prior_seqs = [None]
    pruned = [{"role": "user", "content": "b"}]  # new message, not in prior

    result = remap_history_seq_map(prior_history=prior, prior_seq_map=prior_seqs, pruned_history=pruned)

    assert result == [None]
    assert not any("Identity-based remap failed" in rec.getMessage() for rec in capture_framework_logs)


def test_remap_does_not_warn_when_at_least_one_seq_survived(capture_framework_logs):
    # Partial match on identity still counts as a working invariant.
    kept = {"role": "user", "content": "a"}
    prior = [kept, {"role": "assistant", "content": "b"}]
    pruned = [kept, {"role": "assistant", "content": "new"}]  # second message newly synthesized

    result = remap_history_seq_map(prior_history=prior, prior_seq_map=[1, 2], pruned_history=pruned)

    assert result == [1, None]
    assert not any("Identity-based remap failed" in rec.getMessage() for rec in capture_framework_logs)


# ---------------------------------------------------------------------------
# _ToolCallBatch
# ---------------------------------------------------------------------------


def test_tool_call_batch_default_fields_are_mutable_and_independent():
    ctx = _make_context()
    queue: asyncio.Queue = asyncio.Queue()
    batch = _ToolCallBatch(
        context=ctx,
        event_queue=queue,
        tool_results={},
        tool_request_part_seqs={},
        tool_response_part_seqs={},
        history_cutoff_seq=0,
        completed_count=0,
        expected_tools=3,
        params=LLMCallOverrides(),
        mcp_use_user_credential=False,
        request_context=None,
        turn_reasoning_items=None,
        turn_reasoning_anchor_call_id=None,
    )

    # Mutation of one batch's dicts must not leak through to a fresh instance.
    batch.tool_results["call_a"] = {"result": 1}
    batch.completed_count += 1

    fresh = _ToolCallBatch(
        context=ctx,
        event_queue=queue,
        tool_results={},
        tool_request_part_seqs={},
        tool_response_part_seqs={},
        history_cutoff_seq=0,
        completed_count=0,
        expected_tools=3,
        params=LLMCallOverrides(),
        mcp_use_user_credential=False,
        request_context=None,
        turn_reasoning_items=None,
        turn_reasoning_anchor_call_id=None,
    )
    assert fresh.tool_results == {}
    assert fresh.completed_count == 0


# ---------------------------------------------------------------------------
# ToolExecutor._append_history_message (static helper)
# ---------------------------------------------------------------------------


def test_append_history_message_without_seq_map():
    ctx = _make_context()
    ctx.conversation_history = []

    ToolExecutor._append_history_message(ctx, {"role": "user", "content": "hi"})

    assert ctx.conversation_history == [{"role": "user", "content": "hi"}]
    # No seq_map on the context, so nothing to track.
    assert ctx.conversation_history_seq_map is None


def test_append_history_message_tracks_seq_when_map_present():
    ctx = _make_context()
    ctx.conversation_history = [{"role": "user", "content": "prev"}]
    ctx.conversation_history_seq_map = [1]

    ToolExecutor._append_history_message(ctx, {"role": "assistant", "content": "ok"}, seq=2)

    assert len(ctx.conversation_history) == 2
    assert ctx.conversation_history_seq_map == [1, 2]


def test_append_history_message_defaults_seq_to_none():
    # Newly-appended messages (e.g. the assistant's tool_calls turn) don't
    # have a persisted seq yet — the map should get a ``None`` slot so its
    # length stays in lock-step with conversation_history.
    ctx = _make_context()
    ctx.conversation_history = [{"role": "user", "content": "prev"}]
    ctx.conversation_history_seq_map = [1]

    ToolExecutor._append_history_message(ctx, {"role": "assistant", "content": "new"})

    assert ctx.conversation_history_seq_map == [1, None]


# ---------------------------------------------------------------------------
# ToolExecutor.execute — early-return / seq_map mismatch paths
# ---------------------------------------------------------------------------


class _StubToolManager:
    """Minimal ToolManager stand-in for tests that don't exercise dispatch.

    Post-W2.1 ``ToolExecutor._run_single_tool`` calls ``get_tool(name)`` on
    the manager to retrieve a ``Tool`` or ``SubAgent`` and dispatch by role.
    The tests in this module only drive through the pre-dispatch invariants
    (seq_map reset, assistant-turn recording), so returning ``None`` is
    sufficient — the downstream dispatch raises a handled ``ToolError``
    which the tests don't inspect.
    """

    def __init__(self) -> None:
        self.agent_name = "stub"

    def get_tool(self, _name: str):  # noqa: ANN202
        return None

    def resolve_tool_name(self, name: str) -> str:
        return name

    def has_execution_timeout_override(self, _name: str) -> bool:
        return False


class _StubMemoryManager:
    """No-op memory manager — pruning leaves history untouched."""

    async def manage_conversation_history(self, history, **_kwargs):  # noqa: ANN001
        return history


def _make_executor() -> ToolExecutor:
    return ToolExecutor(
        tool_manager=_StubToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )


@pytest.mark.asyncio
async def test_normal_tool_run_receives_conversation_history():
    captured_kwargs: dict[str, object] = {}

    class _HistoryProbeTool:
        id = "tool_history_probe"
        name = "history_probe"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            captured_kwargs.update(kwargs)

            async def _events():
                yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

            return _events()

    class _HistoryToolManager(_StubToolManager):
        def __init__(self) -> None:
            super().__init__()
            self.tool = _HistoryProbeTool()

        def get_tool(self, _name: str):
            return self.tool

        def has_approval_override(self, _name: str) -> bool:
            return False

    history = [{"role": "user", "content": "previous turn"}]
    executor = ToolExecutor(
        tool_manager=_HistoryToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(conversation_history=history)
    tool_call = {"id": "call_1", "type": "function", "function": {"name": "history_probe", "arguments": "{}"}}

    async for _ in executor.execute(tool_calls=[tool_call], context=ctx):
        pass

    assert captured_kwargs["conversation_history"] is history


@pytest.mark.asyncio
async def test_blocking_tool_execution_overlaps_start_part_persistence(monkeypatch):
    start_entered = asyncio.Event()
    tool_started = asyncio.Event()
    allow_start_finish = asyncio.Event()
    start_finished = asyncio.Event()
    completion_persisted = asyncio.Event()

    async def _start_execution_part(**_kwargs):
        start_entered.set()
        await tool_started.wait()
        await allow_start_finish.wait()
        start_finished.set()

    async def _enqueue_outbox(_handler, _payload):
        assert start_finished.is_set()
        completion_persisted.set()

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        _start_execution_part,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", _enqueue_outbox)

    class _OverlapProbeTool:
        id = "tool_overlap_probe"
        name = "overlap_probe"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            async def _events():
                await start_entered.wait()
                assert not start_finished.is_set()
                tool_started.set()
                yield Event.end(call_id=kwargs["call_id"], result="ok")

            return _events()

    class _OverlapToolManager(_StubToolManager):
        def __init__(self) -> None:
            super().__init__()
            self.tool = _OverlapProbeTool()

        def get_tool(self, _name: str):
            return self.tool

        def has_approval_override(self, _name: str) -> bool:
            return False

    executor = ToolExecutor(
        tool_manager=_OverlapToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", conversation_id="conv_1", verbose=True)
    tool_call = {"id": "call_1", "type": "function", "function": {"name": "overlap_probe", "arguments": "{}"}}

    async def _drain_execution() -> list[Event]:
        return [event async for event in executor.execute(tool_calls=[tool_call], context=ctx)]

    drain_task = asyncio.create_task(_drain_execution())
    await asyncio.wait_for(start_entered.wait(), timeout=1)
    await asyncio.wait_for(tool_started.wait(), timeout=1)
    assert not start_finished.is_set()

    allow_start_finish.set()
    events = await asyncio.wait_for(drain_task, timeout=1)

    assert [event.type for event in events] == [EventType.END]
    assert start_finished.is_set()
    assert completion_persisted.is_set()


@pytest.mark.asyncio
async def test_execute_emits_tool_progress_when_not_verbose():
    class _ProgressTool:
        id = "tool_progress_probe"
        name = "progress_probe"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            async def _events():
                yield Event.delta(
                    call_id=kwargs["call_id"],
                    parent_call_id=kwargs["parent_call_id"],
                    root_call_id=kwargs["root_call_id"],
                    content={"type": "tool_progress", "phase": "working", "status": "Working"},
                    metadata=EventMetadata(
                        content_type=TOOL_PROGRESS_CONTENT_TYPE,
                        additional_data={"live_output": True},
                    ),
                )
                yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

            return _events()

    class _ProgressToolManager(_StubToolManager):
        def __init__(self) -> None:
            super().__init__()
            self.tool = _ProgressTool()

        def get_tool(self, _name: str):
            return self.tool

        def has_approval_override(self, _name: str) -> bool:
            return False

    executor = ToolExecutor(
        tool_manager=_ProgressToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", stream=True, verbose=False)
    tool_call = {"id": "call_1", "type": "function", "function": {"name": "progress_probe", "arguments": "{}"}}

    events = [event async for event in executor.execute(tool_calls=[tool_call], context=ctx)]

    assert len(events) == 1
    assert events[0].type == EventType.DELTA
    assert events[0].content["phase"] == "working"
    assert events[0].metadata.content_type == TOOL_PROGRESS_CONTENT_TYPE


@pytest.mark.asyncio
async def test_execute_returns_immediately_on_empty_tool_calls():
    executor = _make_executor()
    ctx = _make_context(conversation_id="conv_1")

    events = [event async for event in executor.execute(tool_calls=[], context=ctx)]

    assert events == []
    # Early return must not append an assistant turn or touch the seq_map.
    assert ctx.conversation_history == []
    assert ctx.conversation_history_seq_map is None


@pytest.mark.asyncio
async def test_execute_resets_seq_map_on_length_mismatch(capture_framework_logs):
    """A bad seq_map length disables checkpoint reuse with a warning — it
    must never silently corrupt the seq_map by appending to a stale list.
    """
    executor = _make_executor()
    ctx = _make_context(conversation_id="conv_1")
    ctx.conversation_history = [{"role": "user", "content": "hi"}]
    # Intentionally mismatched: history has 1 entry, seq_map has 2.
    ctx.conversation_history_seq_map = [1, 2]

    # Force execute() down the assistant-append path without running any tool
    # by passing a tool_call but stopping the loop quickly via a done event.
    # We don't actually need the dispatch to succeed — we only care about the
    # seq_map reset, which happens before any task spawn.
    tool_call = {"id": "call_1", "type": "function", "function": {"name": "noop", "arguments": "{}"}}

    # Kick off execute but only consume until the assistant message is
    # appended — the subsequent dispatch will hit the stub tool_manager and
    # surface errors, which we don't care about here.
    gen = executor.execute(tool_calls=[tool_call], context=ctx)
    try:
        # Consume at most one event (error from unknown tool is fine); we just
        # need the pre-dispatch invariants to have run.
        async for _ in gen:
            break
    finally:
        await gen.aclose()

    # The mismatch must trigger a warning...
    assert any("conversation_history_seq_map length mismatch" in rec.getMessage() for rec in capture_framework_logs), (
        "Expected length-mismatch warning"
    )
    # ...and reset the seq_map so downstream code doesn't append to a stale list.
    # After reset, execute() re-enables tracking only if it remains None — the
    # assistant message is appended with no seq_map side effect.
    assert ctx.conversation_history_seq_map is None
    # Assistant message is still recorded on the history itself.
    assert any(m.get("tool_calls") == [tool_call] for m in ctx.conversation_history)


@pytest.mark.asyncio
async def test_execute_appends_reasoning_content_when_supplied():
    """If the LLM produced reasoning content, the assistant tool-turn message
    must preserve it so Anthropic's stateless thinking API can replay it.
    """
    executor = _make_executor()
    ctx = _make_context(conversation_id="conv_1")
    ctx.conversation_history = []

    tool_call = {"id": "call_1", "type": "function", "function": {"name": "noop", "arguments": "{}"}}

    gen = executor.execute(
        tool_calls=[tool_call],
        context=ctx,
        content="calling the tool",
        reasoning_content="I should call the tool to find out.",
    )
    try:
        async for _ in gen:
            break
    finally:
        await gen.aclose()

    assistant_turns = [
        m
        for m in ctx.conversation_history
        if m.get("role") in (MessageRole.ASSISTANT, "assistant") and m.get("tool_calls")
    ]
    assert len(assistant_turns) == 1
    turn = assistant_turns[0]
    assert turn["content"] == "calling the tool"
    assert turn["tool_calls"] == [tool_call]
    assert turn["reasoning_content"] == "I should call the tool to find out."


class TestLLMFacingResult:
    """``_llm_facing_result`` strips UI-only routing fields for tools whose
    artifact is rendered separately, but only at the LLM-history boundary —
    the raw dict still flows into ``output_data`` for DB/event paths."""

    def test_strips_artifact_fields_for_listed_tools(self):
        raw = {"artifact_id": "art_abc", "artifact_type": "model_council", "answer": "ok", "rounds_run": 2}
        trimmed = _llm_facing_result(raw, "model_council")
        assert trimmed == {"answer": "ok", "rounds_run": 2}
        # Input dict must NOT be mutated — DB/event paths still need the full fields.
        assert "artifact_id" in raw
        assert "artifact_type" in raw

    def test_strips_for_planning_and_update_plan_too(self):
        raw = {"artifact_id": "art_xyz", "plan_uuid": "uuid", "plan_steps": []}
        for name in ("planning", "update_plan"):
            trimmed = _llm_facing_result(raw, name)
            assert "artifact_id" not in trimmed
            assert trimmed["plan_uuid"] == "uuid"

    def test_passes_through_for_unlisted_tools(self):
        raw = {"artifact_id": "art_abc", "answer": "ok"}
        # Not in the allowlist → must return as-is (same dict reference is fine).
        assert _llm_facing_result(raw, "search_web") is raw

    def test_passes_through_non_dict_results(self):
        # Strings, lists, None — nothing to strip.
        assert _llm_facing_result("raw string", "model_council") == "raw string"
        assert _llm_facing_result([1, 2, 3], "model_council") == [1, 2, 3]
        assert _llm_facing_result(None, "model_council") is None

    def test_handles_missing_tool_name(self):
        raw = {"artifact_id": "art_abc", "answer": "ok"}
        assert _llm_facing_result(raw, None) is raw


@pytest.mark.asyncio
async def test_execute_omits_reasoning_content_key_when_empty():
    """When no reasoning_content is supplied, the key must be absent (not
    set to empty string) so the downstream serializer doesn't emit a dead
    ``reasoning_content: ""`` field to the provider.
    """
    executor = _make_executor()
    ctx = _make_context(conversation_id="conv_1")
    ctx.conversation_history = []

    tool_call = {"id": "call_1", "type": "function", "function": {"name": "noop", "arguments": "{}"}}

    gen = executor.execute(tool_calls=[tool_call], context=ctx, content="")
    try:
        async for _ in gen:
            break
    finally:
        await gen.aclose()

    assistant_turns = [m for m in ctx.conversation_history if m.get("tool_calls")]
    assert len(assistant_turns) == 1
    assert "reasoning_content" not in assistant_turns[0]


class _SingleToolManager(_StubToolManager):
    """Stub manager returning one tool for the call name."""

    def __init__(self, tool) -> None:  # noqa: ANN001
        super().__init__()
        self._tool = tool

    def get_tool(self, _name: str):  # noqa: ANN202
        return self._tool

    def has_approval_override(self, _name: str) -> bool:
        return False


def _tool_call(name: str, call_id: str = "call_1", arguments: str = "{}") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.mark.asyncio
async def test_runner_without_end_records_tool_incomplete():
    """A runner that exhausts without its own END/ERROR yields a ToolIncomplete result.

    Item 4: recording SUCCESS with an empty string would feed the LLM a blank
    tool output; an incomplete execution is recorded instead.
    """

    class _NoEndTool:
        id = "tool_no_end"
        name = "no_end"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            async def _events():
                # A single non-terminal delta, then exhaustion — no END/ERROR.
                yield Event.delta(call_id=kwargs["call_id"], content="working")

            return _events()

    executor = ToolExecutor(
        tool_manager=_SingleToolManager(_NoEndTool()),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    async for _ in executor.execute(tool_calls=[_tool_call("no_end")], context=ctx):
        pass

    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert "ToolIncomplete" in tool_messages[0]["content"]


@pytest.mark.asyncio
async def test_slow_tool_task_reads_its_own_turn_params_not_next_turns(monkeypatch):
    """A tool task from turn N that has not unwound when turn N+1's
    ``execute()`` runs on the SAME executor must read turn N's LLM params.

    ``ToolExecutor.execute()`` runs once per tool turn but the executor
    instance lives for the whole ``_do()``. Pinning the per-turn snapshot
    onto ``_ToolCallBatch`` (not the executor) keeps a straggling task from
    reading the next turn's params. ``run()`` is invoked synchronously inside
    the dispatch task, so the ``model`` it receives is the batch's snapshot —
    this asserts the straggler captured its own turn's value while the next
    turn's ``execute()`` was already in flight with a different one.
    """
    turn1_started = asyncio.Event()
    turn1_release = asyncio.Event()
    seen_models: dict[str, str | None] = {}

    class _ModelProbeTool:
        id = "tool_model_probe"
        name = "model_probe"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            seen_models[kwargs["call_id"]] = kwargs["model"]

            async def _events():
                if kwargs["call_id"] == "turn1_call":
                    turn1_started.set()
                    await turn1_release.wait()
                yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

            return _events()

    class _ModelProbeToolManager(_StubToolManager):
        def __init__(self) -> None:
            super().__init__()
            self.tool = _ModelProbeTool()

        def get_tool(self, _name: str):
            return self.tool

        def has_approval_override(self, _name: str) -> bool:
            return False

    executor = ToolExecutor(
        tool_manager=_ModelProbeToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )

    ctx = _make_context(call_id="agent_call", root_call_id="agent_call")
    ctx.conversation_history = [{"role": "user", "content": "hi"}]
    turn1_call = {"id": "turn1_call", "type": "function", "function": {"name": "model_probe", "arguments": "{}"}}
    turn2_call = {"id": "turn2_call", "type": "function", "function": {"name": "model_probe", "arguments": "{}"}}

    async def _drain_turn1():
        async for _ in executor.execute(
            tool_calls=[turn1_call], context=ctx, params=LLMCallOverrides(model="openai/gpt-5.4")
        ):
            pass

    turn1_task = asyncio.create_task(_drain_turn1())
    await asyncio.wait_for(turn1_started.wait(), timeout=2)

    # Turn 2 runs on the SAME executor while turn 1's task is still blocked.
    # In the pre-fix design this overwrote the executor's per-turn overrides
    # and the straggling turn-1 task would have read turn 2's model.
    async for _ in executor.execute(
        tool_calls=[turn2_call], context=ctx, params=LLMCallOverrides(model="openai/gpt-5.4-mini")
    ):
        pass

    turn1_release.set()
    await asyncio.wait_for(turn1_task, timeout=2)

    assert seen_models["turn1_call"] == "openai/gpt-5.4"
    assert seen_models["turn2_call"] == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_exec_error_persists_error_message_not_repr(monkeypatch):
    """``exec_error`` carries the dict's ``error_message``, not ``str(result)``.

    Item 5: the persisted error_info must be the tool's own message, not the
    repr of the whole result dict.
    """
    captured: dict = {}

    async def _start_execution_part(**_kwargs):
        return None

    async def _enqueue_outbox(_handler, payload):
        captured["error_info"] = payload.get("error_info")

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        _start_execution_part,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", _enqueue_outbox)

    class _ErrorResultTool:
        id = "tool_error_result"
        name = "error_result"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            async def _events():
                yield Event.end(
                    call_id=kwargs["call_id"],
                    result={"error_message": "boom happened", "error_type": "BoomError"},
                )

            return _events()

    executor = ToolExecutor(
        tool_manager=_SingleToolManager(_ErrorResultTool()),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", conversation_id="conv_err", verbose=True)

    async for _ in executor.execute(tool_calls=[_tool_call("error_result")], context=ctx):
        pass

    assert captured["error_info"] == {"error_message": "boom happened"}


@pytest.mark.asyncio
async def test_end_capture_filters_by_call_id_with_nested_dict_end():
    """A nested END (different call_id) carrying a dict result must not become the result.

    Item 6: only the runner's OWN END (call_id == tool_call_id) defines the
    result; the nested END's ``final_seq_counter`` still advances the parent.
    """

    class _NestedEndTool:
        id = "tool_nested_end"
        name = "nested_end"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            call_id = kwargs["call_id"]

            async def _events():
                # A nested child END with a DICT result and a high seq counter,
                # flowing through before the runner's own terminal END.
                yield Event.end(
                    call_id="nested_child",
                    result={"nested": "do-not-surface"},
                    parent_call_id=call_id,
                )
                yield Event.end(call_id=call_id, result={"final": "real-result"})

            return _events()

    executor = ToolExecutor(
        tool_manager=_SingleToolManager(_NestedEndTool()),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    async for _ in executor.execute(tool_calls=[_tool_call("nested_end")], context=ctx):
        pass

    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert "real-result" in tool_messages[0]["content"]
    assert "do-not-surface" not in tool_messages[0]["content"]
