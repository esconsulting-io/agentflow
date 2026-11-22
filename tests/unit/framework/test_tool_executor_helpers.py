"""Unit tests for pure helpers and invariants in framework/agents/tool_executor.py.

These cover the low-level functions extracted from ``ToolExecutor.execute()``.
The helpers are pure / dataclass-shaped, so they don't need the full tool
dispatch scaffolding — a plain ``ExecutionContext`` is enough.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock

from pydantic import BaseModel
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig, count_message_tokens
from framework.agents.history_rebuilder import format_tool_response_content
from framework.agents.message_seq import SEQ_KEY
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import (
    ToolExecutor,
    _background_display_config,
    _build_non_blocking_result,
    _consume_runner_events,
    _emit_non_blocking_start,
    _exception_message,
    _get_call_display_metadata,
    _incomplete_tool_result,
    _is_well_formed_tool_call,
    _normalize_background_status,
    _normalize_terminal_tool_dispatch_outcome,
    _read_max_concurrent_tools_from_env,
    _record_background_task,
    _record_context_error,
    _remember_failed_tool_call,
    _response_part_type_for_dispatch_role,
    _runner_agent_context,
    _should_persist_interaction_event,
    _sub_agent_scoped_history_known_empty,
    _tool_result_retrieval_source_or_none,
    _ToolCallBatch,
)
from framework.context.tool_context import (
    clear_context,
    get_agent_id,
    get_agent_name,
    get_personalization,
    get_tools,
    set_agent_id,
    set_agent_name,
    set_personalization,
    set_tenant_context,
    set_tools,
)
from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.enums import CACHED_TOOL_RESULT_KEY, ExecutionType, MessageRole
from framework.models.executable import (
    USER_INTERACTION_WAIT_START_EVENTS,
    USER_INTERACTION_WAIT_TERMINAL_EVENTS,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
)
from framework.models.memory_policy import MemoryPolicy
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_INCOMPLETE,
    build_execution_part_id,
    response_part_type_for_kind,
)
from framework.tools import result_serialization
from framework.tools.progress import TOOL_PROGRESS_CONTENT_TYPE
from framework.tools.result_bounding import STORED_RESULT_MAX_CHARS, retrieval_hint
from framework.tools.result_cache import CachedResultSource
from framework.tools.result_serialization import (
    completed_without_output_tool_result,
    sub_agent_result_for_parent,
    tool_result_to_json_string,
)
from framework.tools.runtime_context import build_tool_runtime_context

pytestmark = [pytest.mark.unit]


def test_runner_agent_context_restores_parent_tool_catalog() -> None:
    class ChildExecutable:
        @staticmethod
        def _bind_agent_context() -> None:
            set_agent_id("child-id")
            set_agent_name("ChildAgent")

    clear_context()
    set_agent_id("parent-id")
    set_agent_name("ParentAgent")
    set_tools({"parent_tool"})
    try:
        with _runner_agent_context(ChildExecutable()):
            set_tools({"child_tool"})
            assert get_agent_id() == "child-id"
            assert get_agent_name() == "ChildAgent"

        assert get_agent_id() == "parent-id"
        assert get_agent_name() == "ParentAgent"
        assert get_tools() == frozenset({"parent_tool"})
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_sub_agent_entrypoint_suppresses_delegated_personalization(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_run(self, **kwargs):  # noqa: ARG001
        captured["request_context"] = kwargs["request_context"]
        captured["personalization"] = get_personalization()
        if self.name == "FailingDelegatedProfileAgent":
            raise RuntimeError("child failed")
        if False:
            yield

    monkeypatch.setattr(SubAgent, "run", fake_run)
    clear_context()
    parent_personalization = {"aboutUser": "Parent profile"}
    set_personalization(parent_personalization)
    try:
        child = SubAgent(name="DelegatedProfileAgent")
        events = [
            event
            async for event in child.execute_as_tool(
                message="Child task",
                request_context=RuntimeContext(
                    memory_enabled=True,
                    agent_invocation_mode=AgentInvocationMode.DELEGATED,
                    personalization=parent_personalization,
                ),
            )
        ]

        assert events == []
        assert captured["personalization"] is None
        run_request_context = captured["request_context"]
        assert isinstance(run_request_context, RuntimeContext)
        assert run_request_context.personalization is None
        assert get_personalization() == parent_personalization

        failing_child = SubAgent(name="FailingDelegatedProfileAgent")
        with pytest.raises(RuntimeError, match="child failed"):
            _ = [
                event
                async for event in failing_child.execute_as_tool(
                    message="Child task",
                    request_context=RuntimeContext(
                        memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DELEGATED
                    ),
                )
            ]
        assert get_personalization() == parent_personalization
    finally:
        clear_context()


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


def test_get_call_display_metadata_uses_executable_hook():
    class _CallDisplayTool:
        def get_display_metadata(self):
            return {"display_name": "Default Sub-Agent", "icon": "cpu_chip", "description": "Delegate"}

        def get_display_metadata_for_call(self, *, tool_args, display_metadata):
            merged = dict(display_metadata)
            merged["display_name"] = tool_args["display_name"]
            merged["icon_color"] = tool_args["display_color"]
            return merged

    metadata = _get_call_display_metadata(
        tool_obj=_CallDisplayTool(),
        tool_args={
            "display_name": "Implementation reviewer",
            "display_color": "purple",
        },
    )

    assert metadata["display_name"] == "Implementation reviewer"
    assert metadata["icon"] == "cpu_chip"
    assert metadata["icon_color"] == "purple"
    assert metadata["description"] == "Delegate"


def test_get_call_display_metadata_falls_back_to_static_metadata_without_hook():
    class _StaticDisplayTool:
        def get_display_metadata(self):
            return {"display_name": "Research", "icon": "magnifying_glass"}

    metadata = _get_call_display_metadata(
        tool_obj=_StaticDisplayTool(),
        tool_args={"display_name": "Market researcher", "display_color": "purple"},
    )

    assert metadata == {"display_name": "Research", "icon": "magnifying_glass"}


def test_background_display_config_projects_supported_display_fields():
    config = _background_display_config(
        {
            "display_name": "Implementation reviewer",
            "icon": "magnifying_glass",
            "icon_color": "blue",
            "description": "internal only",
        }
    )

    assert config == {
        "display_name": "Implementation reviewer",
        "display_icon": "magnifying_glass",
        "display_icon_color": "blue",
    }


def test_background_display_config_ignores_missing_empty_and_non_string_fields():
    config = _background_display_config(
        {
            "display_name": "",
            "icon": None,
            "icon_color": {"name": "blue"},
        }
    )

    assert config == {}


def test_exception_message_uses_framework_error_message_without_wrapper_prefix():
    error = ToolExecutionError(
        message="Approval request timed out for tool 'calculator'",
        tool_name="calculator",
        error_type="APPROVAL_TIMEOUT",
        is_retryable=False,
    )

    assert _exception_message(error) == "Approval request timed out for tool 'calculator'"
    assert str(error).startswith("ToolExecutionError(Tool: calculator):")


# ---------------------------------------------------------------------------
# _normalize_background_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("queued", "queued"),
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


def test_interaction_wait_classification_keeps_escalation_pending():
    assert EventType.APPROVAL_REQUIRED in USER_INTERACTION_WAIT_START_EVENTS
    assert EventType.APPROVAL_APPROVED in USER_INTERACTION_WAIT_TERMINAL_EVENTS
    assert EventType.APPROVAL_DENIED in USER_INTERACTION_WAIT_TERMINAL_EVENTS
    assert EventType.APPROVAL_TIMEOUT in USER_INTERACTION_WAIT_TERMINAL_EVENTS
    assert EventType.APPROVAL_CANCELLED in USER_INTERACTION_WAIT_TERMINAL_EVENTS
    assert EventType.APPROVAL_ESCALATED not in USER_INTERACTION_WAIT_TERMINAL_EVENTS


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


@pytest.mark.parametrize(
    (
        "result",
        "terminal_event_seen",
        "terminal_end_seen",
        "terminal_error_seen",
        "terminal_outcome",
        "expected_kind",
        "expected_result",
        "expected_status",
        "expected_error",
    ),
    [
        pytest.param(
            None,
            True,
            True,
            False,
            None,
            "completed",
            completed_without_output_tool_result("dispatch_probe"),
            "completed",
            None,
            id="end-none-is-completed-without-output",
        ),
        pytest.param(
            None,
            False,
            False,
            False,
            None,
            "failed",
            _incomplete_tool_result("dispatch_probe"),
            "failed",
            {"error_message": "Tool 'dispatch_probe' did not produce a result before the executor stopped waiting"},
            id="exhausted-none-is-incomplete",
        ),
        pytest.param(
            "",
            True,
            True,
            False,
            None,
            "completed",
            "",
            "completed",
            None,
            id="empty-string-is-real-output",
        ),
        pytest.param(
            {"error_message": "stored business value", "error_type": "BusinessField"},
            True,
            True,
            False,
            None,
            "completed",
            {"error_message": "stored business value", "error_type": "BusinessField"},
            "completed",
            None,
            id="error-looking-business-payload-is-success",
        ),
        pytest.param(
            {"error_message": "remote failed", "error_type": "RemoteError"},
            True,
            False,
            True,
            None,
            "failed",
            {"error_message": "remote failed", "error_type": "RemoteError"},
            "failed",
            {"error_message": "remote failed"},
            id="terminal-error-wins-over-late-cancellation",
        ),
        pytest.param(
            {"status": "queued", "task_id": "task_1", "tool_call_id": "call_1", "mode": "non_blocking"},
            False,
            False,
            False,
            None,
            "background_pending",
            {"status": "queued", "task_id": "task_1", "tool_call_id": "call_1", "mode": "non_blocking"},
            "queued",
            None,
            id="background-dispatch-remains-pending",
        ),
    ],
)
def test_terminal_tool_dispatch_normalization_table(
    result,
    terminal_event_seen,
    terminal_end_seen,
    terminal_error_seen,
    terminal_outcome,
    expected_kind,
    expected_result,
    expected_status,
    expected_error,
):
    outcome = _normalize_terminal_tool_dispatch_outcome(
        tool_name="dispatch_probe",
        result=result,
        is_sub_agent=False,
        terminal_event_seen=terminal_event_seen,
        terminal_end_seen=terminal_end_seen,
        terminal_error_seen=terminal_error_seen,
        terminal_outcome=terminal_outcome,
        terminal_part_seq=17,
    )

    assert outcome.kind == expected_kind
    assert outcome.llm_result == expected_result
    assert outcome.llm_success is (expected_kind != "failed")
    assert outcome.persistence_status == expected_status
    assert outcome.persistence_error_info == expected_error
    assert outcome.terminal_part_seq == 17


def test_terminal_tool_dispatch_persistence_failure_replaces_every_final_projection():
    completed = _normalize_terminal_tool_dispatch_outcome(
        tool_name="dispatch_probe",
        result={"records": [1]},
        is_sub_agent=False,
        terminal_event_seen=True,
        terminal_end_seen=True,
        terminal_error_seen=False,
        terminal_outcome=None,
        terminal_part_seq=23,
    )
    persistence_error = {
        "error_message": "Tool result persistence failed.",
        "error_type": "ToolPersistenceError",
    }

    failed = completed.replaced_by_persistence_failure(persistence_error)
    batch_projection = failed.to_batch_tool_result(
        tool_name="dispatch_probe",
        retrieval_source="tool_response",
        cached_summary={"cache_id": "cache_1"},
    )

    assert failed.kind == "failed"
    assert failed.llm_result == persistence_error
    assert failed.llm_success is False
    assert failed.persistence_output_data == persistence_error
    assert failed.persistence_error_info == {"error_message": "Tool result persistence failed."}
    assert failed.persistence_status == "failed"
    assert failed.terminal_outcome is None
    assert failed.terminal_part_seq == 23
    assert batch_projection == {
        "tool_name": "dispatch_probe",
        "result": persistence_error,
        "success": False,
        "retrieval_source": "tool_response",
    }


@pytest.mark.asyncio
async def test_consume_runner_events_keeps_artifact_ids_private_and_closes_runner():
    class TerminalThenBlockedRunner:
        def __init__(self) -> None:
            self.closed = False
            self.next_calls = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.next_calls += 1
            if self.next_calls == 1:
                return Event.end(
                    call_id="tool_call_1",
                    result={"artifact_ids": ["art_nested", "art_second"]},
                )
            await asyncio.sleep(3600)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    runner = TerminalThenBlockedRunner()
    context = ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=False)
    event_queue = asyncio.Queue()

    result = await _consume_runner_events(
        runner=runner,
        context=context,
        event_queue=event_queue,
        tool_obj=object(),
        tool_name="test_tool",
        tool_call_id="tool_call_1",
        is_sub_agent=False,
        display_metadata=None,
        emit_synthetic_progress=False,
        event_timeout=None,
        persist_foreground_interaction=lambda _event, _context: None,
    )

    assert result.final_result == {"artifact_ids": ["art_nested", "art_second"]}
    assert event_queue.empty()
    assert runner.next_calls == 1
    assert runner.closed is True


@pytest.mark.asyncio
async def test_consume_runner_events_traces_runner_close():
    class TerminalRunner:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return Event.end(call_id="tool_call_1", result={"ok": True})

        async def aclose(self) -> None:
            await asyncio.sleep(0)

    context = ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=False)
    context.persist_trace_phases = True
    event_queue = asyncio.Queue()

    await _consume_runner_events(
        runner=TerminalRunner(),
        context=context,
        event_queue=event_queue,
        tool_obj=object(),
        tool_name="test_tool",
        tool_call_id="tool_call_1",
        is_sub_agent=False,
        display_metadata=None,
        emit_synthetic_progress=False,
        event_timeout=None,
        persist_foreground_interaction=lambda _event, _context: None,
    )

    queued_events = []
    while not event_queue.empty():
        queued_events.append(event_queue.get_nowait())
    close_events = [
        event
        for event in queued_events
        if event.type == EventType.END
        and event.metadata is not None
        and (event.metadata.additional_data or {}).get("phase_name") == "close_tool_runner"
    ]
    assert len(close_events) == 1
    assert close_events[0].parent_call_id == "tool_call_1"


@pytest.mark.asyncio
async def test_consume_runner_events_marks_runner_close_failure():
    class RunnerWithCloseFailure:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return Event.end(call_id="tool_call_1", result={"ok": True})

        async def aclose(self) -> None:
            raise RuntimeError("runner cleanup failed")

    context = ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=False)
    context.persist_trace_phases = True
    event_queue = asyncio.Queue()

    await _consume_runner_events(
        runner=RunnerWithCloseFailure(),
        context=context,
        event_queue=event_queue,
        tool_obj=object(),
        tool_name="test_tool",
        tool_call_id="tool_call_1",
        is_sub_agent=False,
        display_metadata=None,
        emit_synthetic_progress=False,
        event_timeout=None,
        persist_foreground_interaction=lambda _event, _context: None,
    )

    close_events = []
    while not event_queue.empty():
        event = event_queue.get_nowait()
        if (
            event.type == EventType.END
            and event.metadata is not None
            and (event.metadata.additional_data or {}).get("phase_name") == "close_tool_runner"
        ):
            close_events.append(event)

    assert len(close_events) == 1
    assert close_events[0].content["success"] is False
    assert close_events[0].content["result"] == {"closed": False}
    assert close_events[0].content["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_consume_runner_events_marks_base_exception_runner_close_failure():
    class RunnerWithGeneratorExit:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return Event.end(call_id="tool_call_1", result={"ok": True})

        async def aclose(self) -> None:
            raise GeneratorExit("runner cleanup stopped")

    context = ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=False)
    context.persist_trace_phases = True
    event_queue = asyncio.Queue()

    with pytest.raises(GeneratorExit):
        await _consume_runner_events(
            runner=RunnerWithGeneratorExit(),
            context=context,
            event_queue=event_queue,
            tool_obj=object(),
            tool_name="test_tool",
            tool_call_id="tool_call_1",
            is_sub_agent=False,
            display_metadata=None,
            emit_synthetic_progress=False,
            event_timeout=None,
            persist_foreground_interaction=lambda _event, _context: None,
        )

    close_events = []
    while not event_queue.empty():
        event = event_queue.get_nowait()
        if (
            event.type == EventType.END
            and event.metadata is not None
            and (event.metadata.additional_data or {}).get("phase_name") == "close_tool_runner"
        ):
            close_events.append(event)

    assert len(close_events) == 1
    assert close_events[0].content["success"] is False
    assert close_events[0].content["result"] == {"closed": False}
    assert close_events[0].content["error_type"] == "GeneratorExit"


@pytest.mark.asyncio
async def test_synthetic_progress_keeps_owner_in_metadata_not_status_copy():
    class TerminalRunner:
        def __init__(self) -> None:
            self.finished = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.finished:
                raise StopAsyncIteration
            self.finished = True
            return Event.end(call_id="tool_call_1", result={"ok": True})

        async def aclose(self) -> None:
            return None

    event_queue = asyncio.Queue()

    await _consume_runner_events(
        runner=TerminalRunner(),
        context=ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=False),
        event_queue=event_queue,
        tool_obj=object(),
        tool_name="RecordsAgent",
        tool_call_id="tool_call_1",
        is_sub_agent=True,
        display_metadata={"display_name": "Records"},
        emit_synthetic_progress=True,
        event_timeout=None,
        persist_foreground_interaction=lambda _event, _context: None,
    )

    progress_events = []
    while not event_queue.empty():
        event = event_queue.get_nowait()
        if isinstance(event.content, dict) and event.content.get("type") == "tool_progress":
            progress_events.append(event)

    assert [event.content["status"] for event in progress_events] == ["Delegating..."]
    assert all(event.metadata.display_name == "Records" for event in progress_events)


@pytest.mark.asyncio
async def test_consume_runner_events_rejects_malformed_artifact_ids_before_forwarding():
    class MalformedResultRunner:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            return Event.end(call_id="tool_call_1", result={"artifact_ids": ["invalid"]})

        async def aclose(self) -> None:
            self.closed = True

    runner = MalformedResultRunner()
    event_queue = asyncio.Queue()

    with pytest.raises(result_serialization.ToolResultContractError):
        await _consume_runner_events(
            runner=runner,
            context=ExecutionContext(call_id="agent_root", root_call_id="agent_root", verbose=True),
            event_queue=event_queue,
            tool_obj=object(),
            tool_name="test_tool",
            tool_call_id="tool_call_1",
            is_sub_agent=False,
            display_metadata=None,
            emit_synthetic_progress=False,
            event_timeout=None,
            persist_foreground_interaction=lambda _event, _context: None,
        )

    assert event_queue.empty()
    assert runner.closed is True


def test_sub_agent_history_preserves_selected_artifacts_after_long_text():
    artifact_ids = [f"art_{index:03d}" for index in range(75)]
    markers = "".join(
        f'<artifact-marker type="report" id="{artifact_id}" stream_status="complete" has_renderable_payload="true" />'
        for artifact_id in artifact_ids
    )

    history_result = sub_agent_result_for_parent(f"{'x' * (STORED_RESULT_MAX_CHARS + 1)}{markers}")
    serialized = json.loads(tool_result_to_json_string(history_result, tool_name="researcher"))

    assert serialized["artifact_ids"] == artifact_ids
    assert "artifact-marker" not in serialized["preview"]["result"]


def test_sub_agent_history_rebuild_preserves_selected_artifacts_after_long_text():
    part = SimpleNamespace(
        part_type="sub_agent_response",
        output_data={"result": "x" * (STORED_RESULT_MAX_CHARS + 1), "artifact_ids": ["art_replayed"]},
        status="completed",
        tool_name="researcher",
        call_id="call_researcher",
        error_info=None,
        content=None,
    )

    serialized = json.loads(format_tool_response_content(part))

    assert serialized["artifact_ids"] == ["art_replayed"]
    assert "artifact-marker" not in serialized["preview"]["result"]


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


def test_tool_result_retrieval_source_missing_is_silent(monkeypatch):
    warnings: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        "framework.agents.tool_executor.logger.warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    assert _tool_result_retrieval_source_or_none("call_missing_source", {"result": {"ok": True}}) is None
    assert warnings == []


@pytest.mark.parametrize(("role", "source"), [("tool", "tool_response"), ("sub_agent", "sub_agent_response")])
def test_dispatch_role_maps_to_retrieval_response_source(role, source):
    assert _response_part_type_for_dispatch_role(role) == source


def test_dispatch_role_rejects_unknown_role():
    with pytest.raises(ValueError, match="Unsupported dispatch role"):
        _response_part_type_for_dispatch_role("agent")


# ---------------------------------------------------------------------------
# _record_context_error
# ---------------------------------------------------------------------------


def _make_context(**overrides) -> ExecutionContext:
    defaults = {"call_id": "call_test"}
    defaults.update(overrides)
    return ExecutionContext(**defaults)


def _prior_sub_agent_segment(tool_name: str) -> list[dict[str, object]]:
    return [
        {"role": "user", "content": "earlier turn", SEQ_KEY: 1},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "prior_call", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
            ],
            SEQ_KEY: 2,
        },
        {"role": "tool", "tool_call_id": "prior_call", "name": tool_name, "content": "prior result", SEQ_KEY: 3},
    ]


def test_empty_root_history_does_not_prove_scoped_history_is_empty():
    context = _make_context(conversation_id="conv_hydrated_without_root_history", conversation_history=[])

    assert not _sub_agent_scoped_history_known_empty(
        context,
        tool_name="ChildAgent",
        before_seq=10,
        assistant_tool_turn_index=0,
    )


def test_record_context_error_appends_across_calls():
    ctx = _make_context()
    _record_context_error(ctx, "op_a", ValueError("first"))
    _record_context_error(ctx, "op_b", RuntimeError("second"))

    errors = ctx.get_custom_metrics()["persistence_errors"]
    assert errors == [
        {"op": "op_a", "error_type": "ValueError", "error_message": "first"},
        {"op": "op_b", "error_type": "RuntimeError", "error_message": "second"},
    ]


def test_record_context_error_resets_non_list_existing_value():
    # If the metric was clobbered to a non-list value, recording must not raise.
    ctx = _make_context()
    ctx.add_custom_metric("persistence_errors", "not-a-list")

    _record_context_error(ctx, "op", ValueError("x"))

    errors = ctx.get_custom_metrics()["persistence_errors"]
    assert isinstance(errors, list)
    assert len(errors) == 1


def test_remember_failed_tool_call_skips_persistence_errors():
    failed_results: dict[tuple[str, str], dict[str, Any]] = {}

    _remember_failed_tool_call(
        failed_results,
        tool_call_id="call_1",
        tool_name="search",
        tool_call_signature=("search", "json:{}"),
        tool_result_data={
            "success": False,
            "result": {
                "error_type": "ToolPersistenceError",
                "error_message": "result was not persisted",
            },
        },
    )

    assert failed_results == {}


@pytest.mark.asyncio
async def test_persist_foreground_interaction_records_visible_projection(monkeypatch):
    calls: list[dict[str, object]] = []
    tasks: list[asyncio.Task[object]] = []

    async def _record_interaction_event(**kwargs):
        calls.append(kwargs)
        return None

    def _fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_interaction_event",
        _record_interaction_event,
    )
    monkeypatch.setattr("framework.agents.tool_executor.fire_and_forget", _fire_and_forget)

    executor = ToolExecutor(tool_manager=object(), memory_manager=object(), agent_name="MainAgent")  # type: ignore[arg-type]
    context = ExecutionContext(call_id="root_call", root_call_id="root_call", conversation_id="conv_1")
    event = Event(
        type=EventType.APPROVAL_REQUIRED,
        call_id="root_call",
        parent_call_id=None,
        root_call_id="root_call",
        content={"id": "approval_1", "tool_name": "create_meeting", "call_id": "inner_tool_call"},
        seq=17,
    )

    executor._persist_foreground_interaction(event, context)
    await asyncio.gather(*tasks)

    assert calls == [
        {
            "conversation_id": "conv_1",
            "call_id": "root_call",
            "root_call_id": "root_call",
            "event_type": "approval_required",
            "payload": {"id": "approval_1", "tool_name": "create_meeting", "call_id": "inner_tool_call"},
            "seq": 17,
            "parent_call_id": "root_call",
            "part_id": "fg_interaction_root_call_17",
        }
    ]


@pytest.mark.asyncio
async def test_persist_foreground_approval_pending_heartbeat_is_transport_only(monkeypatch):
    calls: list[dict[str, object]] = []
    tasks: list[asyncio.Task[object]] = []

    async def _record_interaction_event(**kwargs):
        calls.append(kwargs)

    def _fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_interaction_event",
        _record_interaction_event,
    )
    monkeypatch.setattr("framework.agents.tool_executor.fire_and_forget", _fire_and_forget)

    executor = ToolExecutor(tool_manager=object(), memory_manager=object(), agent_name="MainAgent")  # type: ignore[arg-type]
    context = ExecutionContext(call_id="root_call", root_call_id="root_call", conversation_id="conv_1")
    event = Event(
        type=EventType.APPROVAL_PENDING,
        call_id="root_call",
        content={"id": "approval_1"},
        seq=18,
    )

    executor._persist_foreground_interaction(event, context)

    assert tasks == []
    assert calls == []


@pytest.mark.asyncio
async def test_persist_foreground_interaction_records_background_failure(monkeypatch):
    tasks: list[asyncio.Task[None]] = []

    async def _record_interaction_event(**_kwargs):
        raise RuntimeError("database unavailable")

    def _fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        async def _run() -> None:
            try:
                await coro
            except RuntimeError as exc:
                if on_error is None:
                    raise
                on_error(exc)

        task = asyncio.create_task(_run())
        tasks.append(task)
        return task

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_interaction_event",
        _record_interaction_event,
    )
    monkeypatch.setattr("framework.agents.tool_executor.fire_and_forget", _fire_and_forget)

    executor = ToolExecutor(tool_manager=object(), memory_manager=object(), agent_name="MainAgent")  # type: ignore[arg-type]
    context = ExecutionContext(call_id="root_call", root_call_id="root_call", conversation_id="conv_1")
    event = Event(
        type=EventType.APPROVAL_REQUIRED,
        call_id="root_call",
        parent_call_id=None,
        root_call_id="root_call",
        content={"id": "approval_1"},
        seq=17,
    )

    executor._persist_foreground_interaction(event, context)
    await asyncio.gather(*tasks)

    assert context.get_custom_metrics()["persistence_errors"] == [
        {
            "op": "ExecutionService.record_interaction_event (background)",
            "error_type": "RuntimeError",
            "error_message": "database unavailable",
        }
    ]


def test_persist_foreground_interaction_records_missing_seq_metric(monkeypatch):
    def _fire_and_forget(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("missing-seq interaction should not enqueue persistence")

    monkeypatch.setattr("framework.agents.tool_executor.fire_and_forget", _fire_and_forget)

    executor = ToolExecutor(tool_manager=object(), memory_manager=object(), agent_name="MainAgent")  # type: ignore[arg-type]
    context = ExecutionContext(call_id="root_call", root_call_id="root_call", conversation_id="conv_1")
    event = Event(
        type=EventType.APPROVAL_REQUIRED,
        call_id="root_call",
        parent_call_id=None,
        root_call_id="root_call",
        content={"id": "approval_1"},
        seq=None,
    )

    executor._persist_foreground_interaction(event, context)

    assert context.get_custom_metrics()["persistence_errors"] == [
        {
            "op": "ExecutionService.record_interaction_event (missing seq)",
            "error_type": "ValueError",
            "error_message": "Interaction event missing seq after reassignment (call_id=root_call)",
        }
    ]


@pytest.mark.parametrize(
    (
        "context_kwargs",
        "is_user_interaction_event",
        "is_sub_agent_dispatch",
        "event_call_id",
        "dispatched_call_id",
        "expected",
    ),
    [
        ({"conversation_id": "conv_1", "verbose": False}, True, False, "root_call", "tool_call", True),
        ({"conversation_id": "conv_1", "verbose": False}, True, False, None, "tool_call", False),
        (
            {"parent_call_id": "root_call", "root_call_id": "root_call", "conversation_id": "conv_1", "verbose": False},
            True,
            False,
            "child_tool_call",
            "child_tool_call",
            False,
        ),
        ({"conversation_id": "conv_1", "verbose": False}, True, True, "root_call", "sub_agent_call", True),
        (
            {"parent_call_id": "root_call", "root_call_id": "root_call", "conversation_id": "conv_1", "verbose": False},
            True,
            True,
            "sub_agent_call",
            "sub_agent_call",
            False,
        ),
        (
            {"parent_call_id": "root_call", "root_call_id": "root_call", "conversation_id": "conv_1", "verbose": True},
            True,
            True,
            "sub_agent_call",
            "sub_agent_call",
            True,
        ),
        (
            {"parent_call_id": "root_call", "root_call_id": "root_call", "conversation_id": "conv_1", "verbose": True},
            True,
            True,
            "nested_tool_call",
            "sub_agent_call",
            False,
        ),
        (
            {"parent_call_id": "root_call", "root_call_id": "root_call", "conversation_id": "conv_1", "verbose": True},
            True,
            False,
            "child_tool_call",
            "child_tool_call",
            True,
        ),
        ({"conversation_id": "conv_1", "verbose": False}, False, True, "sub_agent_call", "sub_agent_call", False),
        ({"verbose": False}, True, True, "root_call", "sub_agent_call", False),
    ],
)
def test_should_persist_interaction_event_owns_the_projection(
    context_kwargs,
    is_user_interaction_event,
    is_sub_agent_dispatch,
    event_call_id,
    dispatched_call_id,
    expected,
):
    assert (
        _should_persist_interaction_event(
            is_user_interaction_event=is_user_interaction_event,
            is_sub_agent_dispatch=is_sub_agent_dispatch,
            event_call_id=event_call_id,
            dispatched_call_id=dispatched_call_id,
            context=_make_context(**context_kwargs),
        )
        is expected
    )


def test_should_persist_interaction_event_skips_non_interaction_events():
    assert (
        _should_persist_interaction_event(
            is_user_interaction_event=False,
            is_sub_agent_dispatch=False,
            event_call_id="root_call",
            dispatched_call_id="tool_call",
            context=_make_context(conversation_id="conv_1", verbose=False),
        )
        is False
    )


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


def test_record_background_task_includes_display_metadata():
    ctx = _make_context()

    _record_background_task(
        ctx,
        {"status": "queued", "task_id": "t1", "tool_call_id": "c1", "mode": "non_blocking"},
        "DefaultSubAgent",
        display_metadata={
            "display_name": "Implementation reviewer",
            "icon": "magnifying_glass",
            "icon_color": "blue",
        },
    )

    entry = ctx.get_custom_metrics()["background_tasks"][0]
    assert entry == {
        "task_id": "t1",
        "tool_call_id": "c1",
        "tool_name": "DefaultSubAgent",
        "status": "queued",
        "mode": "non_blocking",
        "display_name": "Implementation reviewer",
        "display_icon": "magnifying_glass",
        "display_icon_color": "blue",
    }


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
        request_context=None,
        turn_reasoning_items=None,
        turn_reasoning_anchor_call_id=None,
    )
    assert fresh.tool_results == {}
    assert fresh.completed_count == 0


# ---------------------------------------------------------------------------
# ToolExecutor._append_history_message (static helper)
# ---------------------------------------------------------------------------


def test_append_history_message_without_seq_omits_key():
    ctx = _make_context()
    ctx.conversation_history = []

    ToolExecutor._append_history_message(ctx, {"role": "user", "content": "hi"})

    # No seq passed → no ``_seq`` stamped on the message.
    assert ctx.conversation_history == [{"role": "user", "content": "hi"}]
    assert SEQ_KEY not in ctx.conversation_history[0]


def test_append_history_message_stamps_seq_on_message():
    ctx = _make_context()
    ctx.conversation_history = [{"role": "user", "content": "prev", SEQ_KEY: 1}]

    ToolExecutor._append_history_message(ctx, {"role": "assistant", "content": "ok"}, seq=2)

    assert len(ctx.conversation_history) == 2
    assert ctx.conversation_history[1][SEQ_KEY] == 2


# ---------------------------------------------------------------------------
# ToolExecutor.execute — early-return paths
# ---------------------------------------------------------------------------


class _StubToolManager:
    """Minimal ToolManager stand-in for tests that don't exercise dispatch.

    Post-W2.1 ``ToolExecutor._run_single_tool`` calls ``get_tool(name)`` on
    the manager to retrieve a ``Tool`` or ``SubAgent`` and dispatch by role.
    The tests in this module only drive through the pre-dispatch invariants
    (assistant-turn recording), so returning ``None`` is
    sufficient — the downstream dispatch raises a handled ``ToolError``
    which the tests don't inspect.
    """

    def __init__(self) -> None:
        self.agent_name = "stub"

    def get_tool(self, _name: str):  # noqa: ANN202
        return None

    def resolve_tool_name(self, name: str) -> str:
        return name

    def get_locked_arguments(self, _name: str) -> dict:
        return {}

    def has_execution_timeout_override(self, _name: str) -> bool:
        return False


class _StubMemoryManager:
    """No-op memory manager — pruning leaves history untouched.

    Token accounting is delegated to a real manager rather than stubbed: the
    KB-document context budget is computed from those counts, so a fake counter
    would make the budget assertions self-fulfilling.
    """

    def __init__(self):
        self._real_manager = ConversationMemoryManager()

    async def manage_conversation_history(self, history, **_kwargs):  # noqa: ANN001
        return history

    async def count_history_tokens(self, messages, *, model):  # noqa: ANN001
        return await self._real_manager.count_history_tokens(messages, model=model)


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


class _RecheckSession:
    async def __aenter__(self) -> "_RecheckSession":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _RecheckDb:
    """The pre-dispatch recheck shares one session across both authority reads."""

    def async_session_factory(self) -> _RecheckSession:
        return _RecheckSession()


@pytest.mark.asyncio
async def test_tool_batch_rechecks_database_authority_before_dispatch(monkeypatch):
    class _RaceTool:
        id = "tool_race"
        name = "disabled_during_turn"
        role = ExecutionType.TOOL

        def run(self, **_kwargs):
            raise AssertionError("a tool disabled after the LLM response must not run")

    class _RaceToolManager(_StubToolManager):
        tool = _RaceTool()

        def get_tool(self, _name: str):
            return self.tool

    db = _RecheckDb()
    authority_check = AsyncMock(side_effect=RuntimeError("disabled during turn"))
    monkeypatch.setattr("framework.agents.tool_executor.get_database", AsyncMock(return_value=db))
    monkeypatch.setattr("framework.agents.tool_executor.require_active_agent_tools", authority_check)
    executor = ToolExecutor(
        tool_manager=_RaceToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
        agent_id="agent-id",
        expected_tool_fingerprints={"disabled_during_turn": "policy-v1"},
    )
    ctx = _make_context()

    with pytest.raises(RuntimeError, match="disabled during turn"):
        async for _ in executor.execute(
            tool_calls=[_tool_call("disabled_during_turn", call_id="call-race")],
            context=ctx,
        ):
            pass

    authority_check.assert_awaited_once_with(
        db,
        "agent-id",
        {"disabled_during_turn"},
        {"disabled_during_turn": "policy-v1"},
        session=ANY,
        runtime_fingerprints=None,
    )
    assert ctx.conversation_history == []


@pytest.mark.asyncio
async def test_sub_agent_batch_rechecks_relationship_authority_before_dispatch(monkeypatch):
    class _RaceSubAgent:
        id = "child-id"
        _db_agent_id = "child-id"
        name = "RemovedChild"
        role = ExecutionType.SUB_AGENT
        config = SimpleNamespace(available=True)

        def run(self, **_kwargs):
            raise AssertionError("a detached child must not run")

    class _RaceToolManager(_StubToolManager):
        sub_agent = _RaceSubAgent()

        def get_tool(self, _name: str):
            return self.sub_agent

    db = _RecheckDb()
    relationship_check = AsyncMock(side_effect=RuntimeError("relationship disabled during turn"))
    monkeypatch.setattr("framework.agents.tool_executor.get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        "framework.agents.tool_executor.require_active_sub_agent_relationships",
        relationship_check,
    )
    executor = ToolExecutor(
        tool_manager=_RaceToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
        agent_id="parent-id",
        expected_sub_agent_fingerprints={"child-id": "approval-v1"},
    )
    ctx = _make_context()

    with pytest.raises(RuntimeError, match="relationship disabled during turn"):
        async for _ in executor.execute(
            tool_calls=[_tool_call("RemovedChild", call_id="call-child-race")],
            context=ctx,
        ):
            pass

    relationship_check.assert_awaited_once_with(
        db,
        "parent-id",
        {"child-id"},
        {"child-id": "approval-v1"},
        session=ANY,
    )
    assert ctx.conversation_history == []


@pytest.mark.asyncio
async def test_blocking_tool_waits_for_start_part_persistence(monkeypatch):
    start_entered = asyncio.Event()
    tool_started = asyncio.Event()
    allow_start_finish = asyncio.Event()
    start_finished = asyncio.Event()
    completion_persisted = asyncio.Event()

    async def _start_execution_part(**_kwargs):
        start_entered.set()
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
                assert start_finished.is_set()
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
    assert not tool_started.is_set()
    assert not start_finished.is_set()

    allow_start_finish.set()
    events = await asyncio.wait_for(drain_task, timeout=1)

    assert [event.type for event in events] == [EventType.END]
    assert tool_started.is_set()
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
async def test_execute_synthetic_progress_keeps_owner_out_of_running_and_terminal_statuses():
    class _SyntheticProgressTool:
        id = "tool_synthetic_progress_probe"
        name = "synthetic_progress_probe"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False
        progress_updates = ()

        def get_display_metadata(self):
            return {"display_name": "Records"}

        def run(self, **kwargs):
            async def _events():
                yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

            return _events()

    class _SyntheticProgressToolManager(_StubToolManager):
        def __init__(self) -> None:
            super().__init__()
            self.tool = _SyntheticProgressTool()

        def get_tool(self, _name: str):
            return self.tool

        def has_approval_override(self, _name: str) -> bool:
            return False

    executor = ToolExecutor(
        tool_manager=_SyntheticProgressToolManager(),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", stream=True, verbose=False)

    events = [
        event
        async for event in executor.execute(
            tool_calls=[_tool_call("synthetic_progress_probe")],
            context=ctx,
        )
    ]

    progress_events = [
        event for event in events if isinstance(event.content, dict) and event.content.get("type") == "tool_progress"
    ]
    assert [event.content["status"] for event in progress_events] == ["Running...", "Finished."]
    assert all(event.metadata.display_name == "Records" for event in progress_events)


@pytest.mark.asyncio
async def test_execute_returns_immediately_on_empty_tool_calls():
    executor = _make_executor()
    ctx = _make_context(conversation_id="conv_1")

    events = [event async for event in executor.execute(tool_calls=[], context=ctx)]

    assert events == []
    # Early return must not append an assistant turn.
    assert ctx.conversation_history == []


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


class _CapturingSubAgent(SubAgent):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.run_kwargs: dict[str, Any] | None = None
        self.run_count = 0

    async def execute_as_tool(self, **kwargs):  # noqa: ANN003, ANN202
        self.run_kwargs = kwargs
        self.run_count += 1
        yield Event.end(
            call_id=kwargs["call_id"],
            result="ok",
            parent_call_id=kwargs["parent_call_id"],
            root_call_id=kwargs["root_call_id"],
            metadata=EventMetadata(),
        )


def _tool_call(name: str, call_id: str = "call_1", arguments: str = "{}") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class _CapturingToolExecutor(ToolExecutor):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.captured_batch: _ToolCallBatch | None = None

    async def _run_single_tool(self, tool_call: dict[str, Any], batch: _ToolCallBatch) -> None:
        await super()._run_single_tool(tool_call, batch)
        self.captured_batch = batch


@pytest.mark.asyncio
@pytest.mark.parametrize("blocking", [True, False])
@pytest.mark.parametrize(
    ("history_error", "expected_error_type", "expected_retryable"),
    [
        (ConnectionError("scoped history store unavailable"), "SubAgentScopedHistoryReadError", True),
        (TimeoutError("scoped history read timed out"), "SubAgentScopedHistoryReadError", True),
        (KeyError("missing scoped history payload key"), "SubAgentScopedHistoryReadError", False),
        (AttributeError("history object missing role"), "SubAgentScopedHistoryReadError", False),
        (RuntimeError("history parser exploded"), "SubAgentScopedHistoryReadError", False),
    ],
)
async def test_sub_agent_scoped_history_read_failure_blocks_dispatch(
    monkeypatch,
    blocking,
    history_error,
    expected_error_type,
    expected_retryable,
):
    sub_agent = _CapturingSubAgent(name="ScopedHistoryFailureSub", description="test")
    setup_call_order: list[str] = []

    async def fail_history_read(*_args, **_kwargs):
        setup_call_order.append("history_read")
        raise history_error

    get_history = AsyncMock(side_effect=fail_history_read)
    create_job = AsyncMock()
    record_delegated_query = AsyncMock(return_value=None)

    monkeypatch.setattr("framework.agents.tool_executor.get_sub_agent_scoped_history_cached", get_history)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_delegated_query",
        record_delegated_query,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
        AsyncMock(return_value=50_000),
    )
    monkeypatch.setattr("framework.agents.tool_executor.get_status", AsyncMock(return_value=None))
    monkeypatch.setattr("framework.agents.tool_executor.create_job", create_job)
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))

    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(sub_agent),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )

    async def complete_setup():
        return False, []

    def create_setup_coro(*_args, **_kwargs):
        setup_call_order.append("setup")
        return complete_setup()

    persist_setup = Mock(side_effect=create_setup_coro)
    monkeypatch.setattr(executor, "_persist_sub_agent_setup", persist_setup)
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id=f"conv_scoped_history_failure_{blocking}",
        message_id="m1",
        stream=True,
        verbose=False,
        conversation_history=_prior_sub_agent_segment(sub_agent.name),
    )
    for _ in range(10):
        ctx.next_seq()
    tool_call = _tool_call(
        sub_agent.name,
        call_id="call_scoped_history_failure",
        arguments=json.dumps({"message": "now do the same breakdown for Q2", "blocking": blocking}),
    )
    trace_parent_call_id = "agent_trace:phase:7:dispatch_tool_calls"

    events = [
        event
        async for event in executor.execute(
            tool_calls=[tool_call],
            context=ctx,
            content="",
            trace_parent_call_id=trace_parent_call_id,
        )
    ]

    assert sub_agent.run_count == 0
    create_job.assert_not_awaited()
    record_delegated_query.assert_not_awaited()
    persist_setup.assert_not_called()
    assert setup_call_order == ["history_read"]
    get_history.assert_awaited_once()
    assert executor.captured_batch is not None
    result = executor.captured_batch.tool_results["call_scoped_history_failure"]["result"]
    assert result["error_type"] == expected_error_type
    assert result["retryable"] is expected_retryable
    assert result["error_message"].endswith("The sub-agent was not dispatched.")
    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].content["error_type"] == expected_error_type
    assert executor.captured_batch.tool_results["call_scoped_history_failure"]["success"] is False
    persistence_errors = ctx.get_custom_metrics().get("persistence_errors", [])
    assert any(error["op"] == "get_sub_agent_scoped_history_cached" for error in persistence_errors)
    setup_phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and (event.metadata.additional_data or {}).get("phase_name") == "prepare_sub_agent"
    ]
    assert len(setup_phase_ends) == 1
    assert setup_phase_ends[0].parent_call_id == trace_parent_call_id
    assert setup_phase_ends[0].content["success"] is False
    assert setup_phase_ends[0].content["error_type"] == "ToolExecutionError"


@pytest.mark.asyncio
async def test_sub_agent_first_invocation_keeps_empty_history_fast_path(monkeypatch):
    sub_agent = _CapturingSubAgent(name="ScopedHistoryFirstContactSub", description="test")
    get_history = AsyncMock(return_value=[{"role": "user", "content": "should not load"}])
    recall_archival = AsyncMock(return_value=[])
    record_delegated_query = AsyncMock(return_value=None)

    monkeypatch.setattr("framework.agents.tool_executor.get_sub_agent_scoped_history_cached", get_history)
    monkeypatch.setattr("framework.agents.tool_executor.get_user_id", lambda: "auth0|memory-owner")
    monkeypatch.setattr("framework.memory.memory_service.recall_archival_matches", recall_archival)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_delegated_query",
        record_delegated_query,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
        AsyncMock(return_value=60_000),
    )

    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))

    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(sub_agent),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_scoped_history_first_contact",
        message_id="m1",
        user_id="auth0|memory-owner",
        stream=True,
        verbose=False,
        conversation_history=[{"role": MessageRole.USER, "content": "please delegate"}],
    )
    tool_call = _tool_call(
        sub_agent.name,
        call_id="call_scoped_history_first_contact",
        arguments=json.dumps({"message": "please inspect this", "blocking": True}),
    )

    request_context = RuntimeContext(
        memory_enabled=True,
        archival_recall_items=[
            {
                "id": "memory-1",
                "content": "The project codename is Indigo Lantern.",
                "source_conversation_id": "conv-source",
                "scope": "user",
                "agent_id": None,
            },
            {
                "id": "memory-parent-agent",
                "content": "Only the parent agent may use this memory.",
                "source_conversation_id": "conv-parent-source",
                "scope": "agent",
                "agent_id": "ParentAgent",
            },
        ],
    )

    events = [
        event
        async for event in executor.execute(
            tool_calls=[tool_call],
            context=ctx,
            content="",
            request_context=request_context,
            trace_parent_call_id="agent_trace:phase:7:dispatch_tool_calls",
        )
    ]

    assert sub_agent.run_count == 1
    # The child owns its recall policy. With auto-recall disabled it receives
    # no parent recall and performs no recall query.
    recall_archival.assert_not_awaited()
    assert sub_agent.run_kwargs is not None
    assert isinstance(sub_agent.run_kwargs["execution_started_at"], datetime)
    child_context = sub_agent.run_kwargs["request_context"]
    assert child_context.archival_recall_items == []
    assert len(request_context.archival_recall_items) == 2
    assert sub_agent.run_kwargs["conversation_history"] == []
    get_history.assert_not_awaited()
    assert record_delegated_query.await_args.kwargs["user_turn_metadata"] is None
    assert ctx.get_custom_metrics()["sub_agent_scoped_history_empty_fast_path"] is True
    setup_phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and (event.metadata.additional_data or {}).get("trace_phase") is True
        and (event.metadata.additional_data or {}).get("phase_name") == "prepare_sub_agent"
    ]
    assert len(setup_phase_ends) == 1
    assert setup_phase_ends[0].parent_call_id == "agent_trace:phase:7:dispatch_tool_calls"
    assert setup_phase_ends[0].content["success"] is True
    assert setup_phase_ends[0].content["result"]["history_message_count"] == 0
    finalize_phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and (event.metadata.additional_data or {}).get("phase_name") == "finalize_tool_result"
    ]
    assert len(finalize_phase_ends) == 1
    assert finalize_phase_ends[0].parent_call_id == "call_scoped_history_first_contact"


@pytest.mark.asyncio
async def test_sub_agent_dispatch_removes_parent_agent_only_recall_from_blocking_and_background_paths():
    sub_agent = _CapturingSubAgent(name="RecallIsolationSub", description="test")
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(sub_agent),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="ParentAgent",
    )
    request_context = RuntimeContext(
        memory_enabled=True,
        archival_recall_items=[
            {
                "id": "memory-parent-agent",
                "content": "Only the parent agent may use this memory.",
                "source_conversation_id": "conv-parent-source",
                "scope": "agent",
                "agent_id": "ParentAgent",
            }
        ],
        user_prompt_reminder_blocks=[
            "<archival_memory>Only the parent agent may use this memory.</archival_memory>",
            "<goal_mode>keep me</goal_mode>",
        ],
    )
    batch = _ToolCallBatch(
        context=_make_context(call_id="parent-call", root_call_id="parent-call"),
        event_queue=asyncio.Queue(),
        tool_results={},
        tool_request_part_seqs={},
        tool_response_part_seqs={},
        history_cutoff_seq=0,
        completed_count=0,
        expected_tools=1,
        params=LLMCallOverrides(),
        request_context=request_context,
        turn_reasoning_items=None,
        turn_reasoning_anchor_call_id=None,
    )

    make_runner, background_config, setup_task = await executor._build_sub_agent_runner(
        batch,
        sub_agent=sub_agent,
        tool_name=sub_agent.name,
        tool_call_id="child-call",
        raw_args=json.dumps({"message": "research this", "blocking": True}),
        tool_args={"message": "research this", "blocking": True},
        sub_agent_control_field_names=frozenset({"blocking"}),
        start_part_coro=None,
        execution_part_started=False,
        execution_started_at=datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc),
    )

    assert setup_task is None
    background_context = RuntimeContext.from_payload(background_config["request_context"])
    assert background_context.agent_invocation_mode is AgentInvocationMode.DELEGATED
    assert background_context.archival_recall_items == []
    assert background_context.user_prompt_reminder_blocks == ["<goal_mode>keep me</goal_mode>"]

    async for _event in make_runner():
        pass
    assert sub_agent.run_kwargs is not None
    # One instant drives the live child turn's anchor and the background job's
    # copy, so a delegated turn and its scoped rebuild render the same bytes.
    assert background_config["user_turn_started_at"] == sub_agent.run_kwargs["user_turn_started_at"].isoformat()
    blocking_context = sub_agent.run_kwargs["request_context"]
    assert blocking_context.agent_invocation_mode is AgentInvocationMode.DELEGATED
    assert blocking_context.archival_recall_items == []
    assert blocking_context.user_prompt_reminder_blocks == ["<goal_mode>keep me</goal_mode>"]
    assert request_context.archival_recall_items[0]["content"] == "Only the parent agent may use this memory."


class _TerminalResultTool:
    role = ExecutionType.TOOL
    auth = None
    supports_async = False

    def __init__(self, *, name: str, result: Any) -> None:
        self.id = f"tool_{name}"
        self.name = name
        self.result = result

    def get_display_metadata(self):
        return {}

    def run(self, **kwargs):
        async def _events():
            yield Event.end(call_id=kwargs["call_id"], result=self.result)

        return _events()


class _RaisingTool:
    role = ExecutionType.TOOL
    auth = None
    supports_async = False

    def __init__(self, *, name: str) -> None:
        self.id = f"tool_{name}"
        self.name = name

    def get_display_metadata(self):
        return {}

    def run(self, **_kwargs):
        raise RuntimeError("boom happened")


class _CountingRaisingTool(_RaisingTool):
    def __init__(self, *, name: str) -> None:
        super().__init__(name=name)
        self.run_count = 0

    def run(self, **kwargs):
        self.run_count += 1
        return super().run(**kwargs)


class _RetryableRaisingTool(_CountingRaisingTool):
    def run(self, **_kwargs):
        self.run_count += 1
        raise ToolExecutionError(
            message="approval timed out",
            tool_name=self.name,
            is_retryable=True,
            error_type="APPROVAL_TIMEOUT",
            inputs={"a": 1, "b": 2},
        )


class _CountingResultTool(_TerminalResultTool):
    def __init__(self, *, name: str, result: Any) -> None:
        super().__init__(name=name, result=result)
        self.run_count = 0

    def run(self, **kwargs):
        self.run_count += 1
        return super().run(**kwargs)


@pytest.mark.asyncio
async def test_tool_request_persists_signed_reasoning_with_exact_provenance(monkeypatch):
    start_execution_part = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        start_execution_part,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox_1"))
    executor = ToolExecutor(
        tool_manager=_SingleToolManager(_TerminalResultTool(name="lookup", result={"ok": True})),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    context = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_reasoning",
        verbose=True,
    )
    blocks = [{"type": "thinking", "thinking": "step", "signature": "sig"}]
    provenance = {"model": "anthropic/claude-sonnet-4-6"}

    async for _ in executor.execute(
        tool_calls=[_tool_call("lookup", call_id="tool_1")],
        context=context,
        thinking_blocks=blocks,
        reasoning_provenance=provenance,
    ):
        pass

    assert start_execution_part.await_args.kwargs["extra_metadata"] == {
        "thinking_blocks": blocks,
        "reasoning_provenance": provenance,
    }
    # The live same-turn message states its provenance too, so the dispatch
    # fence never has to trust an unmarked message.
    live_assistant = next(
        message
        for message in context.conversation_history
        if message.get("role") == MessageRole.ASSISTANT and "thinking_blocks" in message
    )
    assert live_assistant["reasoning_provenance"] == provenance


@pytest.mark.asyncio
async def test_repeated_identical_failed_tool_call_is_short_circuited():
    tool = _CountingRaisingTool(name="repeat_failure")
    executor = ToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)
    first_call = _tool_call("repeat_failure", call_id="call_1", arguments='{"b":2,"a":1}')
    repeated_call = _tool_call("repeat_failure", call_id="call_2", arguments='{"a":1,"b":2}')

    first_events = [event async for event in executor.execute(tool_calls=[first_call], context=ctx)]
    repeated_events = [event async for event in executor.execute(tool_calls=[repeated_call], context=ctx)]

    assert tool.run_count == 1
    assert [event.content["error_type"] for event in first_events if event.type == EventType.ERROR] == ["RuntimeError"]
    assert [event.content["error_type"] for event in repeated_events if event.type == EventType.ERROR] == [
        "RepeatedFailedToolCall"
    ]
    tool_messages = [message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 2
    assert "already failed during this run" in tool_messages[1]["content"]


@pytest.mark.asyncio
async def test_repeated_identical_failed_tool_call_persists_synthetic_result(monkeypatch):
    enqueue_outbox_mock = AsyncMock(return_value="outbox_1")
    start_execution_part_mock = AsyncMock(return_value=None)
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", enqueue_outbox_mock)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        start_execution_part_mock,
    )

    tool = _CountingRaisingTool(name="repeat_failure_persisted")
    executor = ToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_repeat_failure_persisted",
        verbose=True,
    )

    async for _event in executor.execute(
        tool_calls=[
            _tool_call("repeat_failure_persisted", call_id="call_1", arguments='{"a":1,"b":2}'),
        ],
        context=ctx,
    ):
        pass
    async for _event in executor.execute(
        tool_calls=[
            _tool_call("repeat_failure_persisted", call_id="call_2", arguments='{"a":1,"b":2}'),
        ],
        context=ctx,
    ):
        pass

    assert tool.run_count == 1
    assert start_execution_part_mock.await_count == 2
    assert enqueue_outbox_mock.await_count == 2
    repeated_payload = enqueue_outbox_mock.await_args_list[1].args[1]
    assert repeated_payload["part_id"] == build_execution_part_id("conv_repeat_failure_persisted", "call_2")
    assert repeated_payload["status"] == "failed"
    assert repeated_payload["output_data"]["error_type"] == "RepeatedFailedToolCall"


@pytest.mark.asyncio
async def test_repeated_identical_retryable_failure_is_short_circuited():
    tool = _RetryableRaisingTool(name="repeat_retryable_failure")
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    first_events = [
        event
        async for event in executor.execute(
            tool_calls=[_tool_call("repeat_retryable_failure", call_id="call_1", arguments='{"a":1,"b":2}')],
            context=ctx,
        )
    ]
    assert executor.captured_batch is not None
    first_result = executor.captured_batch.tool_results["call_1"]["result"]
    repeated_events = [
        event
        async for event in executor.execute(
            tool_calls=[_tool_call("repeat_retryable_failure", call_id="call_2", arguments='{"a":1,"b":2}')],
            context=ctx,
        )
    ]

    assert tool.run_count == 1
    first_error = [event.content for event in first_events if event.type == EventType.ERROR][0]
    assert first_error["error_type"] == "APPROVAL_TIMEOUT"
    repeated_error = [event.content for event in repeated_events if event.type == EventType.ERROR][0]
    assert repeated_error["error_type"] == "RepeatedFailedToolCall"
    assert executor.captured_batch is not None
    repeated_result = executor.captured_batch.tool_results["call_2"]["result"]
    assert first_result["retryable"] is True
    assert repeated_result["retryable"] is False


@pytest.mark.asyncio
async def test_repeated_unknown_tool_call_is_not_short_circuited():
    executor = _make_executor()
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)
    tool_call = _tool_call("unknown_tool", call_id="call_1")
    repeated_tool_call = _tool_call("unknown_tool", call_id="call_2")

    first_events = [event async for event in executor.execute(tool_calls=[tool_call], context=ctx)]
    repeated_events = [event async for event in executor.execute(tool_calls=[repeated_tool_call], context=ctx)]

    assert [event.content["error_type"] for event in first_events if event.type == EventType.ERROR] == ["ValueError"]
    assert [event.content["error_type"] for event in repeated_events if event.type == EventType.ERROR] == ["ValueError"]


@pytest.mark.asyncio
async def test_repeated_identical_successful_tool_call_is_allowed():
    tool = _CountingResultTool(name="repeat_success", result={"ok": True})
    executor = ToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    async for _event in executor.execute(
        tool_calls=[_tool_call("repeat_success", call_id="call_1", arguments='{"b":2,"a":1}')],
        context=ctx,
    ):
        pass
    async for _event in executor.execute(
        tool_calls=[_tool_call("repeat_success", call_id="call_2", arguments='{"a":1,"b":2}')],
        context=ctx,
    ):
        pass

    assert tool.run_count == 2
    tool_messages = [message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 2
    assert all("RepeatedFailedToolCall" not in message["content"] for message in tool_messages)


class _TerminalNoneErrorTool(_TerminalResultTool):
    def __init__(self, *, name: str) -> None:
        super().__init__(name=name, result=None)

    def run(self, **kwargs):
        async def _events():
            yield Event(EventType.ERROR, call_id=kwargs["call_id"], content=None)

        return _events()


class _TerminalErrorPayloadTool(_TerminalResultTool):
    def run(self, **kwargs):
        async def _events():
            yield Event(EventType.ERROR, call_id=kwargs["call_id"], content=self.result)

        return _events()


class _NoArgs(BaseModel):
    pass


class _TerminalStringSubAgent:
    role = ExecutionType.SUB_AGENT
    auth = None
    supports_async = False
    args_schema = _NoArgs
    control_field_names = frozenset()
    approval_config = None
    config = SimpleNamespace(available=True, memory_policy=MemoryPolicy(), retrieval_mode="both")
    _db_agent_id = None

    def __init__(self, *, name: str, result: str) -> None:
        self.id = f"sub_agent_{name}"
        self.name = name
        self.result = result

    def get_display_metadata(self):
        return {}

    def _extract_message_from_tool_input(self, raw_args: str) -> str:
        return raw_args

    def execute_as_tool(self, **kwargs):
        async def _events():
            yield Event.end(call_id=kwargs["call_id"], result=self.result)

        return _events()


async def _execute_terminal_result_tool(
    *,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    result: Any,
    active_model: str | None = None,
    tool_arguments: str = "{}",
    system_messages: list[dict[str, Any]] | None = None,
    runtime_context_messages: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> tuple[ExecutionContext, _ToolCallBatch, list[dict[str, Any]]]:
    cache_calls: list[dict[str, Any]] = []

    async def _skip_cache_large_result(**kwargs):
        cache_calls.append(kwargs)
        return None

    monkeypatch.setattr("framework.agents.tool_executor.cache_large_result", _skip_cache_large_result)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(_TerminalResultTool(name=tool_name, result=result)),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)
    ctx.active_model = active_model

    async for _ in executor.execute(
        tool_calls=[_tool_call(tool_name, arguments=tool_arguments)],
        context=ctx,
        system_messages=system_messages,
        runtime_context_messages=runtime_context_messages,
        tools=tools,
    ):
        pass

    assert executor.captured_batch is not None
    return ctx, executor.captured_batch, cache_calls


def _kb_document_page(source_lines: list[str], *, start_line: int = 1) -> str:
    end_line = start_line + len(source_lines) - 1
    return (
        "**Knowledge Base Document:** source.txt\n"
        "**KB ID:** kb-1\n"
        "**Document ID:** doc-1\n"
        "**Size:** 1,000,000 bytes\n"
        f"**Lines:** {start_line}-{end_line} of {end_line}\n\n"
        "**Content:**\n" + "\n".join(source_lines)
    )


@pytest.mark.asyncio
async def test_read_kb_document_history_preserves_more_than_the_legacy_character_cap(monkeypatch):
    source_text = "source paragraph\n" * 20_000
    assert len(source_text) > 262_144

    ctx, _batch, _cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="read_kb_document",
        result=source_text,
        active_model="openai/gpt-5.4",
    )

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    assert json.loads(tool_message["content"]) == source_text


@pytest.mark.asyncio
async def test_a_narrowed_kb_document_page_publishes_its_next_start_line(monkeypatch):
    source_lines = [f"SOURCE-LINE-{index:06d} " + ("alpha beta gamma " * 8) for index in range(1, 20_001)]
    source_text = _kb_document_page(source_lines)

    ctx, _batch, _cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="read_kb_document",
        result=source_text,
        active_model="openai/gpt-5.4-mini",
    )

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    decoded = json.loads(tool_message["content"])
    assert isinstance(decoded, str)
    assert len(decoded) < len(source_text)
    assert decoded.startswith(source_text[:100])
    next_start_line = int(decoded.rsplit("\n\n**Next:** start_line=", 1)[1])
    assert (
        f"**Next:** start_line={next_start_line}\n**Lines:** 1-{next_start_line - 1} of {len(source_lines)}\n\n"
        in decoded
    )
    assert source_lines[next_start_line - 2] in decoded
    assert source_lines[next_start_line - 1] not in decoded
    assert source_lines[-1] not in decoded


@pytest.mark.asyncio
async def test_read_kb_document_returns_a_graceful_history_error_when_context_has_no_room(monkeypatch):
    ctx, _batch, _cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="read_kb_document",
        result="document source text " * 10_000,
        active_model="openai/gpt-5.4-mini",
        system_messages=[{"role": MessageRole.SYSTEM, "content": "occupied " * 300_000}],
    )

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    decoded = json.loads(tool_message["content"])
    assert decoded["error_type"] == "ContextBudgetExceeded"
    assert decoded["retryable"] is False


@pytest.mark.parametrize("failure_stage", ["occupied_history", "document_result"])
@pytest.mark.asyncio
async def test_read_kb_document_returns_a_graceful_history_error_when_token_accounting_fails(
    monkeypatch,
    failure_stage,
):
    if failure_stage == "occupied_history":

        async def _fail_token_count(*_args, **_kwargs):
            raise RuntimeError("tokenizer unavailable")

        monkeypatch.setattr(_StubMemoryManager, "count_history_tokens", _fail_token_count)
    else:

        def _fail_result_token_count(**_kwargs):
            raise RuntimeError("tokenizer unavailable")

        monkeypatch.setattr(result_serialization, "_litellm_token_counter", _fail_result_token_count)
    ctx, _batch, _cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="read_kb_document",
        result="document source text " * 10_000,
        active_model="openai/gpt-5.4-mini",
    )

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    decoded = json.loads(tool_message["content"])
    assert decoded["error_type"] == "ContextBudgetUnavailable"
    assert decoded["retryable"] is False


@pytest.mark.asyncio
async def test_read_kb_document_result_fits_the_real_recent_history_budget(monkeypatch):
    source_text = _kb_document_page(["large source sentence with varied tokens" for _ in range(100_000)])
    model = "openai/gpt-5.4-mini"
    context_window = result_serialization.get_model_context_window(model)
    assert context_window is not None
    context_sample = "prior conversation detail " * 1_000
    sample_tokens = await count_message_tokens([{"role": MessageRole.USER, "content": context_sample}], model)
    # Occupy more than the recent tail while leaving room for a bounded document.
    # Provider context-window updates must not turn this into the no-room case.
    prior_context = context_sample * int(context_window * 0.78 / sample_tokens)

    async def _skip_cache_large_result(**_kwargs):
        return None

    monkeypatch.setattr("framework.agents.tool_executor.cache_large_result", _skip_cache_large_result)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(  # type: ignore[arg-type]
            _TerminalResultTool(name="read_kb_document", result=source_text)
        ),
        memory_manager=ConversationMemoryManager(
            config=MemoryConfig(enable_summarization=False, recent_tail_pct=0.40),
        ),
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)
    ctx.active_model = model
    ctx.conversation_history.append({"role": MessageRole.USER, "content": prior_context})
    occupied_history = list(ctx.conversation_history)

    system_messages = [{"role": MessageRole.SYSTEM, "content": "system policy " * 2_000}]
    runtime_context_messages = [{"role": MessageRole.USER, "content": "runtime page and memory context " * 2_000}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{index}",
                "description": "tool description " * 50,
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        }
        for index in range(20)
    ]

    async for _ in executor.execute(
        tool_calls=[_tool_call("read_kb_document")],
        context=ctx,
        system_messages=system_messages,
        runtime_context_messages=runtime_context_messages,
        tools=tools,
        response_reserve_tokens=20_000,
    ):
        pass

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    assert "\n\n**Next:** start_line=" in json.loads(tool_message["content"])
    context_window = result_serialization.get_model_context_window(ctx.active_model)
    assert context_window is not None
    complete_request = [
        *occupied_history,
        tool_message,
        *system_messages,
        *runtime_context_messages,
        {"role": MessageRole.SYSTEM, "content": json.dumps(tools, ensure_ascii=False)},
    ]
    complete_request_tokens = await count_message_tokens(complete_request, ctx.active_model)
    assert complete_request_tokens <= int(context_window - 20_000)


def _owned_retrieval_fixture(monkeypatch, *, call_id, tool_name, payload, part_type="tool_response"):
    """Supply the persistence boundary for serialization tests; execute the real access predicate.

    Real PostgreSQL authorization/privacy cases remain authoritative in the
    integration suite. These unit cases exercise result fitting and paging.
    """
    set_tenant_context("cache-tenant")
    part = SimpleNamespace(
        id=f"part_{call_id}",
        call_id=call_id,
        tool_name=tool_name,
        part_type=part_type,
        status="completed",
        output_data=payload,
        extra_metadata={},
        parent_call_id="agent_call",
        root_call_id="agent_call",
        replaced_at=None,
    )

    async def _response(conversation_id, requested_call_id):
        assert (conversation_id, requested_call_id) == ("conv_1", call_id)
        return part

    async def _responses_by_cache_id(conversation_id, cache_id):
        assert (conversation_id, cache_id) == ("conv_1", "cr_123456abcdef")
        return []

    async def _scalar(statement):
        values = statement.compile().params.values()
        assert all(value in values for value in (part.id, "conv_1", "cache-user", "cache-agent"))
        return part.id

    @asynccontextmanager
    async def _session():
        yield SimpleNamespace(scalar=_scalar)

    monkeypatch.setattr("tools.internal.cached_result.ConversationService.get_execution_response_by_call_id", _response)
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_including_replaced", _response
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_responses_by_cache_id", _responses_by_cache_id
    )
    monkeypatch.setattr("framework.database.connection.get_async_session", _session)
    monkeypatch.setattr("framework.database.connection.resolved_tenant_name", lambda: "cache-tenant")


@pytest.mark.asyncio
async def test_get_cached_result_fitting_payload_reaches_live_tool_history_complete(monkeypatch):
    payload = {"rows": [{"id": "one"}, {"id": "two"}], "total": 2}
    _owned_retrieval_fixture(monkeypatch, call_id="call_cached_source", tool_name="search_records", payload=payload)

    class _Cache:
        async def get_source(self, conversation_id: str, cache_id: str):
            assert conversation_id == "conv_1"
            assert cache_id == "cr_123456abcdef"
            return CachedResultSource(payload, "search_records", "call_cached_source", datetime.now(timezone.utc))

    def _authenticated_runtime(**kwargs):
        return build_tool_runtime_context(**{**kwargs, "agent_id": "cache-agent"})

    monkeypatch.setattr("framework.agents.tool_executor.build_tool_runtime_context", _authenticated_runtime)

    async def _skip_cache_large_result(**_kwargs):
        return None

    monkeypatch.setattr("tools.internal.cached_result.get_result_cache", lambda: _Cache())
    monkeypatch.setattr("framework.agents.tool_executor.cache_large_result", _skip_cache_large_result)
    monkeypatch.setattr("framework.agents.tool_executor.ExecutionService.start_execution_part", AsyncMock())
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox_1"))
    from tools.internal.cached_result import get_cached_result

    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(get_cached_result.get()),  # type: ignore[arg-type]
        memory_manager=ConversationMemoryManager(
            config=MemoryConfig(),
        ),
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_1",
        verbose=True,
        tenant_id="cache-tenant",
        user_id="cache-user",
    )

    ctx.active_model = "anthropic/claude-sonnet-4-5"

    async for _ in executor.execute(
        tool_calls=[
            _tool_call(
                "get_cached_result",
                call_id="call_hydrate",
                arguments='{"cache_id":"cr_123456abcdef"}',
            )
        ],
        context=ctx,
    ):
        pass

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    assert json.loads(tool_message["content"]) == payload
    assert "tool_result_truncated" not in tool_message["content"]


@pytest.mark.asyncio
async def test_live_tool_history_retrieval_hint_matches_db_rebuild_for_truncated_dict(monkeypatch):
    payload = {
        "records": [{"id": f"rec_{index}", "description": "x" * 80} for index in range(100)],
        "next_page": "cursor_2",
    }

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "STORED_RESULT_MAX_CHARS", 1000)

        ctx, _batch, _cache_calls = await _execute_terminal_result_tool(
            monkeypatch=budget_patch,
            tool_name="oversized_fixture",
            result=payload,
        )
        live_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
        rebuilt_content = format_tool_response_content(
            SimpleNamespace(
                output_data=payload,
                tool_name="oversized_fixture",
                call_id="call_1",
                status="completed",
                error_info=None,
                content=None,
                part_type="tool_response",
            )
        )

    live_payload = json.loads(live_message["content"])
    rebuilt_payload = json.loads(rebuilt_content)

    assert live_payload == rebuilt_payload
    assert live_payload["tool_result_truncated"] is True
    assert live_payload["retrieval"] == retrieval_hint("call_1", source=response_part_type_for_kind("tool"))
    assert [cut["path"] for cut in live_payload["truncations"]] == ["records"]


@pytest.mark.asyncio
async def test_live_sub_agent_oversized_string_is_retrievable_as_root_text(monkeypatch):
    oversized = "alpha " + ("x" * 5_000) + " omega"

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "STORED_RESULT_MAX_CHARS", 1000)

        executor = _CapturingToolExecutor(
            tool_manager=_SingleToolManager(  # type: ignore[arg-type]
                _TerminalStringSubAgent(name="writer_agent", result=oversized)
            ),
            memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
            agent_name="TestAgent",
        )
        ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

        async for _ in executor.execute(tool_calls=[_tool_call("writer_agent", call_id="call_subagent")], context=ctx):
            pass

        live_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
        live_payload = json.loads(live_message["content"])

        _owned_retrieval_fixture(
            budget_patch,
            call_id="call_subagent",
            tool_name="writer_agent",
            payload={"result": oversized, "type": "string"},
            part_type="sub_agent_response",
        )

        async def _unexpected_request_lookup(_conversation_id: str, _call_id: str):
            raise AssertionError("request lookup should not run when the response row exists")

        budget_patch.setattr(
            "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
            _unexpected_request_lookup,
        )
        from tools.internal.cached_result import get_cached_result

        runtime = build_tool_runtime_context(
            call_id="hydrate_test",
            parent_call_id="agent_call",
            root_call_id="agent_call",
            conversation_id="conv_1",
            agent_id="cache-agent",
            tenant_id="cache-tenant",
            user_id="cache-user",
            result_model="anthropic/claude-sonnet-4-5",
            result_budget_tokens=256,
        )
        first = await get_cached_result("call_subagent", runtime=runtime)
        pages = [first]
        while pages[-1]["next_start_char"] is not None:
            pages.append(
                await get_cached_result("call_subagent", start_char=pages[-1]["next_start_char"], runtime=runtime)
            )

    assert live_payload["tool_result_truncated"] is True
    assert live_payload["tool_name"] == "writer_agent"
    assert live_payload["preview"].startswith("alpha ")
    assert live_payload["retrieval"] == retrieval_hint("call_subagent", source=response_part_type_for_kind("sub_agent"))
    assert first["kind"] == "text"
    assert first["path"] == ""
    assert first["total_chars"] == len(oversized)
    assert "".join(page["text"] for page in pages) == oversized


@pytest.mark.asyncio
async def test_terminal_end_with_none_result_records_completed_without_output_marker(monkeypatch):
    ctx, batch, cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="empty_result",
        result=None,
    )

    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    expected_result = {
        "status": "completed",
        "result": None,
        "note": "Tool 'empty_result' completed without returning any output.",
    }
    assert json.loads(tool_messages[0]["content"]) == expected_result
    assert batch.tool_results["call_1"]["result"] == expected_result
    assert batch.tool_results["call_1"]["success"] is True
    assert cache_calls == []


@pytest.mark.asyncio
async def test_terminal_end_with_empty_string_result_preserves_empty_string(monkeypatch):
    ctx, batch, cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="empty_string_result",
        result="",
    )

    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == ""
    assert batch.tool_results["call_1"]["result"] == ""
    assert batch.tool_results["call_1"]["success"] is True
    assert cache_calls == []


@pytest.mark.parametrize(
    ("tool_name", "payload"),
    [
        (
            "partial_result",
            {
                "data": [1],
                "error_message": "2 of 10 fetches failed",
                "error_type": "PartialFetchWarning",
            },
        ),
        (
            "business_result",
            {
                "error_message": "stored business value",
                "error_type": "BusinessField",
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_terminal_result_with_error_message_payload_remains_success(monkeypatch, tool_name, payload):
    ctx, batch, cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name=tool_name,
        result=payload,
    )

    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == payload
    assert batch.tool_results["call_1"]["result"] == payload
    assert batch.tool_results["call_1"]["success"] is True
    assert cache_calls == []


@pytest.mark.asyncio
async def test_malformed_artifact_ids_fail_the_tool_terminal(monkeypatch):
    ctx, batch, cache_calls = await _execute_terminal_result_tool(
        monkeypatch=monkeypatch,
        tool_name="malformed_artifact_result",
        result={"artifact_ids": ["invalid"]},
    )

    history_result = json.loads(
        next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)["content"]
    )
    assert history_result["error_type"] == "ToolResultContractError"
    assert batch.tool_results["call_1"]["success"] is False
    assert cache_calls == []


@pytest.mark.asyncio
async def test_cached_summary_preserves_reserved_artifact_ids(monkeypatch):
    enqueue_outbox_mock = AsyncMock(return_value="outbox_1")
    tool = _TerminalResultTool(
        name="cached_artifact_result",
        result={"artifact_ids": ["art_selected"], "large": "payload"},
    )
    tool.cache = "always"
    monkeypatch.setattr(
        "framework.agents.tool_executor.cache_large_result",
        AsyncMock(return_value={"summary": "cached", "cache_id": "cache_1"}),
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", enqueue_outbox_mock)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_cached_artifact_result",
        verbose=True,
    )

    async for _ in executor.execute(tool_calls=[_tool_call(tool.name)], context=ctx):
        pass

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    history_result = json.loads(tool_message["content"])
    assert history_result == {
        "summary": "cached",
        "cache_id": "cache_1",
        "artifact_ids": ["art_selected"],
    }
    assert tool_message[CACHED_TOOL_RESULT_KEY] == history_result
    assert enqueue_outbox_mock.await_args.args[1]["extra_metadata"][CACHED_TOOL_RESULT_KEY] == history_result


@pytest.mark.asyncio
async def test_cached_summary_trace_labels_completeness(monkeypatch):
    tool = _TerminalResultTool(
        name="cached_trace_result",
        result={"records": [{"id": "record-1"}]},
    )
    tool.cache = "always"

    async def _reserve_tool_seq_block(_conversation_id: str) -> tuple[int, int]:
        return 1_000_000, 1_000_000 + 65536

    # A persisting tool context reserves its own seq block before it runs.
    monkeypatch.setattr("framework.agents.tool_executor.reserve_owned_seq_block", _reserve_tool_seq_block)
    monkeypatch.setattr(
        "framework.agents.tool_executor.cache_large_result",
        AsyncMock(
            return_value={
                "summary": {"total": 1},
                "cache_id": "cr_trace123456",
                "summary_completeness": "lossy",
            }
        ),
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox_1"))
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_cached_trace",
        persist_trace_phases=True,
        verbose=True,
    )

    events = [event async for event in executor.execute(tool_calls=[_tool_call(tool.name)], context=ctx)]

    cache_events = [event for event in events if event.metadata and event.metadata.display_name == "Result Cache"]
    assert [event.type for event in cache_events] == [EventType.START, EventType.END]
    assert cache_events[1].content["result"] == {
        "tool_name": "cached_trace_result",
        "cache_id": "cr_trace123456",
        "summary_completeness": "lossy",
        "written": True,
    }


@pytest.mark.asyncio
async def test_cache_optimization_failure_cannot_turn_successful_tool_into_failure(monkeypatch):
    enqueue_outbox_mock = AsyncMock(return_value="outbox_1")
    tool = _TerminalResultTool(
        name="cache_failure_after_success",
        result={"records": [{"id": "record-1"}]},
    )
    tool.cache = "always"
    monkeypatch.setattr(
        "framework.agents.tool_executor.cache_large_result",
        AsyncMock(side_effect=RuntimeError("summarizer registry unavailable")),
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", enqueue_outbox_mock)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(tool),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(
        call_id="agent_call",
        root_call_id="agent_call",
        conversation_id="conv_cache_failure",
        verbose=True,
    )

    async for _ in executor.execute(tool_calls=[_tool_call(tool.name)], context=ctx):
        pass

    assert executor.captured_batch is not None
    result = executor.captured_batch.tool_results["call_1"]
    assert result["success"] is True
    assert result["result"] == {"records": [{"id": "record-1"}]}
    assert result["cached_summary"] is None
    history_result = json.loads(
        next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)["content"]
    )
    assert history_result == {"records": [{"id": "record-1"}]}


@pytest.mark.asyncio
async def test_raised_tool_exception_serializes_compact_error_without_traceback():
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(_RaisingTool(name="raising_tool")),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    events = [event async for event in executor.execute(tool_calls=[_tool_call("raising_tool")], context=ctx)]

    assert executor.captured_batch is not None
    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    decoded = json.loads(tool_messages[0]["content"])
    assert decoded == {"error_message": "boom happened", "error_type": "RuntimeError"}
    assert "Traceback" not in tool_messages[0]["content"]
    assert executor.captured_batch.tool_results["call_1"]["success"] is False
    from framework.streaming.event_json import event_to_public_dict

    public_errors = [event_to_public_dict(event) for event in events if event.type == EventType.ERROR]
    assert len(public_errors) == 1
    assert public_errors[0]["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert public_errors[0]["content"]["request_id"] == "agent_call"
    assert "boom happened" not in json.dumps(public_errors)


@pytest.mark.asyncio
async def test_mcp_auth_exception_preserves_only_safe_jit_connection_details():
    class _McpAuthError(RuntimeError):
        error_type = "MCP_AUTH_REQUIRED"
        details = {
            "auth_type": "oauth",
            "credential_scope": "user",
            "reason": "missing_credential",
            "resume_safe": True,
            "server_id": "server-1",
            "server_name": "Linear",
            "provider_token": "must-not-leak",
            "inputs": {"api_key": "nested-secret"},
        }

    class _McpAuthTool(_RaisingTool):
        def run(self, **_kwargs):
            raise _McpAuthError("Connect your account")

    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(_McpAuthTool(name="mcp_linear")),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    events = [event async for event in executor.execute(tool_calls=[_tool_call("mcp_linear")], context=ctx)]

    tool_message = next(message for message in ctx.conversation_history if message.get("role") == MessageRole.TOOL)
    decoded = json.loads(tool_message["content"])
    assert decoded["error_type"] == "MCP_AUTH_REQUIRED"
    assert decoded["details"] == {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": "missing_credential",
        "resume_safe": True,
        "server_id": "server-1",
        "server_name": "Linear",
    }
    assert "provider_token" not in decoded["details"]

    from framework.streaming.event_json import event_to_public_dict

    public_errors = [event_to_public_dict(event) for event in events if event.type == EventType.ERROR]
    assert len(public_errors) == 1
    assert public_errors[0]["content"]["details"] == decoded["details"]
    assert "must-not-leak" not in json.dumps(public_errors)
    assert "nested-secret" not in json.dumps(public_errors)


@pytest.mark.asyncio
async def test_terminal_error_event_with_extra_fields_remains_failure(monkeypatch):
    cache_calls: list[dict[str, Any]] = []

    async def _skip_cache_large_result(**kwargs):
        cache_calls.append(kwargs)
        return None

    payload = {
        "error_message": "remote service failed",
        "error_type": "RemoteServiceError",
        "details": {"request_id": "req_123"},
    }
    monkeypatch.setattr("framework.agents.tool_executor.cache_large_result", _skip_cache_large_result)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(_TerminalErrorPayloadTool(name="enriched_error", result=payload)),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    async for _ in executor.execute(tool_calls=[_tool_call("enriched_error")], context=ctx):
        pass

    assert executor.captured_batch is not None
    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == payload
    assert executor.captured_batch.tool_results["call_1"]["success"] is False
    assert cache_calls == []


@pytest.mark.asyncio
async def test_terminal_error_with_none_result_records_incomplete_error(monkeypatch):
    cache_calls: list[dict[str, Any]] = []

    async def _skip_cache_large_result(**kwargs):
        cache_calls.append(kwargs)
        return None

    monkeypatch.setattr("framework.agents.tool_executor.cache_large_result", _skip_cache_large_result)
    executor = _CapturingToolExecutor(
        tool_manager=_SingleToolManager(_TerminalNoneErrorTool(name="empty_error")),  # type: ignore[arg-type]
        memory_manager=_StubMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    ctx = _make_context(call_id="agent_call", root_call_id="agent_call", verbose=True)

    async for _ in executor.execute(tool_calls=[_tool_call("empty_error")], context=ctx):
        pass

    assert executor.captured_batch is not None
    expected_result = {
        "error_message": "Tool 'empty_error' did not produce a result before the executor stopped waiting",
        "error_type": "ToolIncomplete",
        "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    }
    tool_messages = [m for m in ctx.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == expected_result
    assert executor.captured_batch.tool_results["call_1"]["result"] == expected_result
    assert executor.captured_batch.tool_results["call_1"]["success"] is False
    assert cache_calls == []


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
async def test_plain_tool_dispatch_never_injects_parent_turn_model(monkeypatch):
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
            seen_models[kwargs["call_id"]] = kwargs.get("model")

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

    assert seen_models == {"turn1_call": None, "turn2_call": None}


@pytest.mark.asyncio
async def test_exec_error_persists_error_message_not_repr(monkeypatch):
    """``exec_error`` carries the error event's message, not ``str(result)``.

    Item 5: the persisted error_info must be the tool's own message, not a repr
    of the whole result payload.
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

    class _ErrorEventTool:
        id = "tool_error_result"
        name = "error_result"
        role = ExecutionType.TOOL
        auth = None
        supports_async = False

        def get_display_metadata(self):
            return {}

        def run(self, **kwargs):
            async def _events():
                yield Event.error(
                    call_id=kwargs["call_id"],
                    error_message="boom happened",
                    error_type="BoomError",
                )

            return _events()

    executor = ToolExecutor(
        tool_manager=_SingleToolManager(_ErrorEventTool()),  # type: ignore[arg-type]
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
    result.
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
