import asyncio
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.tool_executor import ToolExecutionPersistenceError, ToolExecutor
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.job_control.job_identity import async_job_id
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    TERMINAL_OUTCOME_USER_STOPPED,
    ExecutionType,
    build_execution_part_id,
)
from agentflow_core.models.executable import Event, EventMetadata, EventType, ExecutionContext
from agentflow_core.tool_results.response_content import format_tool_response_content
from agentflow_core.tool_results.result_serialization import completed_without_output_tool_result
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


class _FakeMemoryManager:
    """Stands in for the memory manager; the tool executor only evicts through it."""


class _FakeTool:
    args_schema = None
    side_effects = "none"
    parallel_safe = True
    name = "search_web"
    role = ExecutionType.TOOL
    auth = "service"
    supports_async = True
    async_execution = "worker"
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "search_web"
    description = None
    source_type = None

    def get_display_metadata(self):
        return {}

    async def run(self, **kwargs):
        yield Event.end(call_id=kwargs["call_id"], result={"ok": True})


class _ProbeTool(_FakeTool):
    def __init__(self):
        self.ran = False

    async def run(self, **kwargs):
        self.ran = True
        yield Event.end(call_id=kwargs["call_id"], result={"ok": True})


class _ResultTool(_FakeTool):
    def __init__(self, result):
        self.result = result

    async def run(self, **kwargs):
        yield Event.end(call_id=kwargs["call_id"], result=self.result)


class _FakeToolManager:
    def resolve_tool_name(self, name):
        return name

    def get_tool(self, name):
        if name == "search_web":
            return _FakeTool()
        return None

    def get_effective_approval_config(self, tool_name):
        return None

    def has_approval_override(self, tool_name):
        return False

    def get_approval_override(self, tool_name):
        return None

    def get_locked_arguments(self, tool_name):
        return {}

    def has_execution_timeout_override(self, tool_name):
        return False


class _ProbeToolManager(_FakeToolManager):
    def __init__(self, tool: _ProbeTool):
        self.tool = tool

    def get_tool(self, name):
        if name == "search_web":
            return self.tool
        return None


class _ResultToolManager(_FakeToolManager):
    def __init__(self, result):
        self.tool = _ResultTool(result)

    def get_tool(self, name):
        if name == "search_web":
            return self.tool
        return None


class _UnknownToolManager(_FakeToolManager):
    """Returns no tool for any name — the realistic unknown-tool lookup path."""

    def get_tool(self, name):
        return None


class _OrderingTool(_FakeTool):
    def __init__(self, order):
        self._order = order

    async def run(self, **kwargs):
        self._order.append("tool_run")
        yield Event.end(call_id=kwargs["call_id"], result={"ok": True})


class _OrderingToolManager(_FakeToolManager):
    def __init__(self, order):
        self._order = order

    def get_tool(self, name):
        if name == "search_web":
            return _OrderingTool(self._order)
        return None


class _HangingTool(_FakeTool):
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def run(self, **kwargs):
        self.calls.append(kwargs["call_id"])
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        yield Event.end(call_id=kwargs["call_id"], result={"ok": True})


class _HangingToolManager(_FakeToolManager):
    def __init__(self, tool: _HangingTool):
        self.tool = tool

    def get_tool(self, name):
        if name == "search_web":
            return self.tool
        return None


@pytest.fixture
def background_execution_context(monkeypatch):
    configure_test_internal_proxy(monkeypatch)
    set_full_context_fixture(
        bearer_token="foreground-token-not-persisted",
        tenant_id="tenant_a",
        user_id=canonical_test_user_id("auth0|user_123"),
        agent_id="agent_db_1",
    )
    yield
    clear_context()


def _outbox_payload(enqueue_mock):
    """Return the payload dict passed to the first ``enqueue_outbox`` await.

    ``ToolExecutor._run_single_tool`` routes completion persistence through the
    outbox (``enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, payload)``). Tests
    assert against the stored payload directly since the handler itself is a
    background fire-and-forget that needs a live tenant DB.
    """
    handler, payload = enqueue_mock.await_args.args
    assert handler == HANDLER_COMPLETE_EXECUTION_PART
    return payload


def _assert_user_stopped_result(result: dict) -> None:
    assert result["cancelled"] is True
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED


@pytest.mark.asyncio
async def test_non_blocking_tool_marked_cancelled_when_root_cancelled(background_execution_context):
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )

    token = asyncio.Event()
    token.set()
    context = ExecutionContext(
        call_id="agent_root_1",
        root_call_id="agent_root_1",
        conversation_id="conv_1",
        message_id="msg_1",
        cancellation_token=token,
    )

    tool_calls = [
        {
            "id": "tool_call_1",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":false}',
            },
        }
    ]

    with (
        patch("agentflow_core.agents.tool_runners.create_job", new=AsyncMock(return_value=None)),
        patch("agentflow_core.agents.tool_runners.get_status", new=AsyncMock(return_value=None)),
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_1"),
        ) as enqueue_mock,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    await asyncio.sleep(0)

    enqueue_mock.assert_awaited_once()
    payload = _outbox_payload(enqueue_mock)
    assert payload["part_id"] == build_execution_part_id("conv_1", "tool_call_1")
    assert payload["status"] == "cancelled"
    # No seq in the payload: the terminal response seq is reserved at apply
    # time so a stale local seq can never collide with the conversation-seq index.
    assert "seq" not in payload


@pytest.mark.asyncio
async def test_tool_executor_rejects_tools_outside_selected_scope():
    tool = _ProbeTool()
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        allowed_tool_names={"resolve_users"},
    )
    context = ExecutionContext(call_id="agent_root_1", root_call_id="agent_root_1")
    tool_calls = [
        {
            "id": "tool_call_1",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test"}',
            },
        }
    ]

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    assert tool.ran is False
    assert any(event.type == EventType.ERROR for event in events)
    assert context.conversation_history[-1]["tool_call_id"] == "tool_call_1"
    assert "not available in this execution scope" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_tool_completion_persistence_failure_fails_the_turn():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(
        call_id="agent_root_persist",
        root_call_id="agent_root_persist",
        conversation_id="conv_persist",
        message_id="msg_persist",
    )
    tool_calls = [
        {
            "id": "tool_call_persist",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]

    with (
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(side_effect=RuntimeError("database write failed")),
        ),
    ):
        events = []
        with pytest.raises(ToolExecutionPersistenceError) as raised:
            async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
                events.append(event)

    assert (raised.value.tool_call_id, raised.value.operation) == (
        "tool_call_persist",
        "ExecutionService.complete_execution_part",
    )
    assert [(event.call_id, event.content.get("error_type")) for event in events if event.type == EventType.ERROR] == [
        ("tool_call_persist", "ToolPersistenceError")
    ]


@pytest.mark.parametrize(
    ("runner_result", "expected_llm_result", "expected_output_data"),
    [
        pytest.param(
            None,
            completed_without_output_tool_result("search_web"),
            completed_without_output_tool_result("search_web"),
            id="end-none",
        ),
        pytest.param("", "", {"result": "", "type": "string"}, id="empty-string"),
        pytest.param(
            {"error_message": "stored business value", "error_type": "BusinessField"},
            {"error_message": "stored business value", "error_type": "BusinessField"},
            {"error_message": "stored business value", "error_type": "BusinessField"},
            id="error-looking-business-payload",
        ),
    ],
)
@pytest.mark.asyncio
async def test_terminal_projection_matches_live_history_outbox_and_replay(
    runner_result,
    expected_llm_result,
    expected_output_data,
):
    executor = ToolExecutor(
        tool_manager=_ResultToolManager(runner_result),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(
        call_id="agent_root_projection",
        root_call_id="agent_root_projection",
        conversation_id="conv_projection",
        message_id="msg_projection",
        verbose=True,
    )
    tool_calls = [
        {
            "id": "tool_call_projection",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"projection"}'},
        }
    ]

    with (
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox", new=AsyncMock(return_value="outbox_1")
        ) as enqueue_mock,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    payload = _outbox_payload(enqueue_mock)
    tool_message = next(message for message in context.conversation_history if message.get("role") == MessageRole.TOOL)
    replay_content = format_tool_response_content(
        SimpleNamespace(
            output_data=payload["output_data"],
            error_info=payload["error_info"],
            status=payload["status"],
            tool_name="search_web",
            call_id="tool_call_projection",
            part_type="tool_response",
        )
    )

    assert payload["status"] == "completed"
    assert payload["error_info"] is None
    assert payload["output_data"] == expected_output_data
    assert json.loads(tool_message["content"]) == expected_llm_result
    assert json.loads(replay_content) == expected_llm_result


@pytest.mark.parametrize("tool_call_id", ["", "   ", None])
@pytest.mark.asyncio
async def test_malformed_tool_call_dropped_before_assistant_message(tool_call_id):
    """A malformed tool call (blank/None id) must not be advertised in the
    assistant message — otherwise the next LLM request 400s with an orphaned
    ``tool_calls`` entry. The drop is recorded on the context-error channel.
    """
    tool = _ProbeTool()
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_1", root_call_id="agent_root_1")
    tool_calls = [
        {
            "id": tool_call_id,
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test"}',
            },
        }
    ]

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    # The single call was malformed and dropped: nothing ran, no assistant
    # tool_calls message was appended (so no orphan is sent to the next turn).
    assert tool.ran is False
    assert events == []
    [notice] = context.conversation_history
    assert notice["role"] == MessageRole.USER
    assert "were not executed" in notice["content"]

    persistence_errors = context.get_custom_metrics().get("persistence_errors") or []
    assert len(persistence_errors) == 1
    assert persistence_errors[0]["op"] == "ToolExecutor.malformed_tool_call"
    assert persistence_errors[0]["error_type"] == "ValueError"
    assert "Dropped malformed tool call" in persistence_errors[0]["error_message"]


@pytest.mark.asyncio
async def test_tool_rejects_blocking_false_when_async_not_declared():
    tool = _ProbeTool()
    tool.supports_async = False
    tool.auth = "service"
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_policy", root_call_id="agent_root_policy")
    tool_calls = [
        {
            "id": "tool_call_policy",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":false}',
            },
        }
    ]

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    assert tool.ran is False
    assert any(event.type == EventType.ERROR for event in events)
    assert "does not support async execution" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_user_auth_tool_requires_live_bearer_token():
    set_full_context_fixture(bearer_token=None, tenant_id="tenant_a", user_id=canonical_test_user_id("auth0|user_123"))
    tool = _ProbeTool()
    tool.auth = "user"
    tool.supports_async = False
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_user_auth", root_call_id="agent_root_user_auth")
    tool_calls = [
        {
            "id": "tool_call_user_auth",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"test"}'},
        }
    ]

    try:
        events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]
    finally:
        clear_context()

    assert tool.ran is False
    assert any(event.type == EventType.ERROR for event in events)
    assert "requires user auth" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_internal_auth_tool_requires_installation_proxy(monkeypatch):
    configure_test_internal_proxy(monkeypatch, available=False)
    set_full_context_fixture(bearer_token=None, tenant_id="tenant_a", user_id=canonical_test_user_id("auth0|user_123"))
    tool = _ProbeTool()
    tool.auth = "internal"
    tool.supports_async = False
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_internal_auth", root_call_id="agent_root_internal_auth")
    tool_calls = [
        {
            "id": "tool_call_internal_auth",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"test"}'},
        }
    ]

    try:
        events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]
    finally:
        clear_context()

    assert tool.ran is False
    assert any(event.type == EventType.ERROR for event in events)
    assert "requires the installation’s internal proxy authentication" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_service_auth_tool_has_no_generic_framework_credential_requirement():
    clear_context()
    tool = _ProbeTool()
    tool.auth = "service"
    tool.supports_async = False
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_service_auth", root_call_id="agent_root_service_auth")
    tool_calls = [
        {
            "id": "tool_call_service_auth",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"test"}'},
        }
    ]

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    assert tool.ran is True
    assert not any(event.type == EventType.ERROR for event in events)
    assert context.conversation_history[-1]["tool_call_id"] == "tool_call_service_auth"
    assert json.loads(context.conversation_history[-1]["content"]) == {"ok": True}


@pytest.mark.asyncio
async def test_mixed_malformed_and_valid_tool_calls_stay_consistent():
    """When the model emits one malformed and one well-formed tool call, the
    assistant ``tool_calls`` and the appended ``tool`` result rows must be the
    SAME set: only the well-formed call appears in both, and the malformed one
    is recorded as a context error.
    """
    tool = _ProbeTool()
    executor = ToolExecutor(
        tool_manager=_ProbeToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(
        call_id="agent_root_mixed",
        root_call_id="agent_root_mixed",
        conversation_id="conv_mixed",
        message_id="msg_mixed",
    )
    tool_calls = [
        {
            "id": "",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"bad"}'},
        },
        {
            "id": "tool_call_good",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"good"}'},
        },
    ]

    with (
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_mixed"),
        ),
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    assert tool.ran is True

    assistant_messages = [m for m in context.conversation_history if m.get("role") == MessageRole.ASSISTANT]
    assert len(assistant_messages) == 1
    advertised_ids = [tc["id"] for tc in assistant_messages[0]["tool_calls"]]
    assert advertised_ids == ["tool_call_good"]

    tool_messages = [m for m in context.conversation_history if m.get("role") == MessageRole.TOOL]
    result_ids = [m["tool_call_id"] for m in tool_messages]
    # Every advertised tool_call has exactly one matching tool result row and
    # vice versa — no orphaned tool_call is sent to the next LLM request.
    assert sorted(result_ids) == sorted(advertised_ids)

    persistence_errors = context.get_custom_metrics().get("persistence_errors") or []
    assert len(persistence_errors) == 1
    assert persistence_errors[0]["op"] == "ToolExecutor.malformed_tool_call"


@pytest.mark.asyncio
async def test_tool_lookup_failure_records_result_and_does_not_hang_queue():
    executor = ToolExecutor(
        tool_manager=_UnknownToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(call_id="agent_root_1", root_call_id="agent_root_1")
    tool_calls = [
        {
            "id": "tool_call_registry",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test"}',
            },
        }
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    events = await asyncio.wait_for(_collect_events(), timeout=1.0)

    assert any(event.type == EventType.ERROR and "Unknown tool or sub-agent" in str(event.content) for event in events)
    assert context.conversation_history[-1]["tool_call_id"] == "tool_call_registry"
    assert "Unknown tool or sub-agent" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_blocking_tool_awaits_execution_start_before_running_tool():
    order: list[str] = []
    executor = ToolExecutor(
        tool_manager=_OrderingToolManager(order),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(
        call_id="agent_root_start_gate",
        root_call_id="agent_root_start_gate",
        conversation_id="conv_start_gate",
        message_id="msg_start_gate",
    )
    tool_calls = [
        {
            "id": "tool_call_start_gate",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]

    async def _start_part(**_kwargs):
        await asyncio.sleep(0)
        order.append("start_persisted")

    with (
        patch(
            "agentflow_core.execution.recording.ExecutionService.start_execution_part",
            new=AsyncMock(side_effect=_start_part),
        ) as start_part,
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_start_gate"),
        ),
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    start_part.assert_awaited_once()
    assert order == ["start_persisted", "tool_run"]


@pytest.mark.asyncio
async def test_non_blocking_tool_returns_queued_handle_for_worker_processing(background_execution_context):
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
        sub_agent_parent_id="executing-child-id",
    )
    context = ExecutionContext(
        call_id="agent_root_2",
        root_call_id="agent_root_2",
        conversation_id="conv_2",
        message_id="msg_2",
    )
    tool_calls = [
        {
            "id": "tool_call_2",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":false}',
            },
        }
    ]

    with (
        patch("agentflow_core.agents.tool_runners.create_job", new=AsyncMock(return_value=None)) as create_job_mock,
        patch("agentflow_core.agents.tool_runners.get_status", new=AsyncMock(return_value=None)) as get_status_mock,
        patch(
            "agentflow_core.execution.recording.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ) as start_part,
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_2"),
        ) as enqueue_mock,
    ):
        events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    metadata = create_job_mock.await_args.kwargs["metadata"]
    get_status_mock.assert_awaited_once_with(async_job_id("tool", "conv_2", "tool_call_2"))
    assert metadata.config["operation"] == "tool_async"
    assert metadata.config["background_auth_mode"] == "internal_proxy"
    assert metadata.config["tool_auth"] == "service"
    assert metadata.config["tool_supports_async"] is True
    assert metadata.config["agent_id"] == "agent_db_1"
    assert metadata.config["executing_agent_id"] == "executing-child-id"
    assert metadata.config["tool_call_id"] == "tool_call_2"
    assert metadata.config["raw_args"] == '{"blocking": false, "query": "test"}'
    assert "verbosity" not in metadata.config

    start_kwargs = start_part.await_args.kwargs
    assert start_kwargs["call_id"] == "tool_call_2"
    assert start_kwargs["part_type"] == "tool_request"
    assert start_kwargs["status"] == "queued"
    # Queued non-blocking tools persist via the ``start_execution_part`` write;
    # completion is the worker's responsibility, so no outbox enqueue happens here.
    enqueue_mock.assert_not_awaited()

    background_tasks = context.get_custom_metrics().get("background_tasks") or []
    assert background_tasks == [
        {
            "task_id": async_job_id("tool", "conv_2", "tool_call_2"),
            "tool_call_id": "tool_call_2",
            "tool_name": "search_web",
            "status": "queued",
            "mode": "non_blocking",
        }
    ]

    start_event = next(event for event in events if event.type == EventType.START and event.call_id == "tool_call_2")
    assert start_event.metadata is not None
    assert start_event.metadata.additional_data["execution_status"] == "queued"


@pytest.mark.asyncio
async def test_non_blocking_tool_returns_existing_handle_without_new_execution_part(background_execution_context):
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    context = ExecutionContext(
        call_id="agent_root_existing",
        root_call_id="agent_root_existing",
        conversation_id="conv_existing",
        message_id="msg_existing",
    )
    tool_calls = [
        {
            "id": "tool_call_existing",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":false}',
            },
        }
    ]

    with (
        patch("agentflow_core.agents.tool_runners.create_job", new=AsyncMock(return_value=None)) as create_job_mock,
        patch(
            "agentflow_core.agents.tool_runners.get_status", new=AsyncMock(return_value={"status": "running"})
        ) as get_status_mock,
        patch(
            "agentflow_core.execution.recording.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ) as start_part,
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_existing"),
        ) as enqueue_mock,
    ):
        events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    create_job_mock.assert_not_awaited()
    get_status_mock.assert_awaited_once_with(async_job_id("tool", "conv_existing", "tool_call_existing"))
    start_part.assert_not_awaited()
    enqueue_mock.assert_not_awaited()

    background_tasks = context.get_custom_metrics().get("background_tasks") or []
    assert background_tasks == [
        {
            "task_id": async_job_id("tool", "conv_existing", "tool_call_existing"),
            "tool_call_id": "tool_call_existing",
            "tool_name": "search_web",
            "status": "running",
            "mode": "non_blocking",
        }
    ]

    start_event = next(
        event for event in events if event.type == EventType.START and event.call_id == "tool_call_existing"
    )
    assert start_event.metadata is not None
    assert start_event.metadata.additional_data["execution_status"] == "running"


@pytest.mark.asyncio
async def test_blocking_tool_preserves_cancelled_persisted_status():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    token.set()
    context = ExecutionContext(
        call_id="agent_root_3",
        root_call_id="agent_root_3",
        conversation_id="conv_3",
        message_id="msg_3",
        cancellation_token=token,
    )
    tool_calls = [
        {
            "id": "tool_call_3",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]

    with (
        patch(
            "agentflow_core.execution.recording.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_3"),
        ) as enqueue_mock,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

        # Allow fire-and-forget background tasks to complete.
        await asyncio.sleep(0)

    payload = _outbox_payload(enqueue_mock)
    assert payload["part_id"] == build_execution_part_id("conv_3", "tool_call_3")
    assert payload["status"] == "cancelled"
    _assert_user_stopped_result(payload["output_data"])


@pytest.mark.asyncio
async def test_blocking_tool_is_interrupted_when_root_token_is_cancelled_mid_call():
    tool = _HangingTool()
    executor = ToolExecutor(
        tool_manager=_HangingToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_mid_cancel",
        root_call_id="agent_root_mid_cancel",
        conversation_id="conv_mid_cancel",
        message_id="msg_mid_cancel",
        cancellation_token=token,
    )
    tool_calls = [
        {
            "id": "tool_call_mid_cancel",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    with (
        patch(
            "agentflow_core.execution.recording.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_mid_cancel"),
        ) as enqueue_mock,
    ):
        collect_task = asyncio.create_task(_collect_events())
        await asyncio.wait_for(tool.started.wait(), timeout=1.0)

        token.set()
        events = await asyncio.wait_for(collect_task, timeout=1.0)

    assert tool.cancelled.is_set()
    cancelled_events = [
        event
        for event in events
        if event.type == EventType.END
        and isinstance(event.content.get("result"), dict)
        and event.content["result"].get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
    ]
    assert cancelled_events

    payload = _outbox_payload(enqueue_mock)
    assert payload["part_id"] == build_execution_part_id("conv_mid_cancel", "tool_call_mid_cancel")
    assert payload["status"] == "cancelled"
    _assert_user_stopped_result(payload["output_data"])

    tool_messages = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    _assert_user_stopped_result(json.loads(tool_messages[0]["content"]))


@pytest.mark.asyncio
async def test_cancelled_batch_keeps_one_terminal_result_for_each_admitted_call(monkeypatch):
    tool = _HangingTool()
    tool.parallel_safe = False
    executor = ToolExecutor(
        tool_manager=_HangingToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_batch_cancel",
        root_call_id="agent_root_batch_cancel",
        conversation_id="conv_batch_cancel",
        message_id="msg_batch_cancel",
        cancellation_token=token,
    )
    tool_calls = [
        {
            "id": "tool_call_batch_1",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"first","blocking":true}'},
        },
        {
            "id": "tool_call_batch_2",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"second","blocking":true}'},
        },
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    with (
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("agentflow_core.agents.tool_executor.enqueue_outbox", new=AsyncMock(return_value="outbox_row_batch")),
    ):
        collect_task = asyncio.create_task(_collect_events())
        await asyncio.wait_for(tool.started.wait(), timeout=1.0)

        token.set()
        await asyncio.wait_for(collect_task, timeout=1.0)

    assert tool.calls == ["tool_call_batch_1"]
    tool_messages = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
    assert {message["tool_call_id"] for message in tool_messages} == {"tool_call_batch_1", "tool_call_batch_2"}
    for message in tool_messages:
        _assert_user_stopped_result(json.loads(message["content"]))


class _FloodingHangTool(_FakeTool):
    """Emits enough verbose nested events to saturate the bounded event queue,
    then hangs — so a force-cancel arrives while the tool's terminal put is
    blocked on a full queue.
    """

    def __init__(self, flood_count: int):
        self._flood_count = flood_count
        self.closed = asyncio.Event()

    async def run(self, **kwargs):
        call_id = kwargs["call_id"]
        try:
            for i in range(self._flood_count):
                yield Event.delta(call_id=call_id, content=f"chunk-{i}")
            await asyncio.Event().wait()
        finally:
            self.closed.set()
        yield Event.end(call_id=call_id, result={"ok": True})


class _FloodingHangToolManager(_FakeToolManager):
    def __init__(self, tool: _FloodingHangTool):
        self.tool = tool

    def get_tool(self, name):
        if name == "search_web":
            return self.tool
        return None


@pytest.mark.asyncio
async def test_force_cancel_records_result_even_when_terminal_put_is_blocked(monkeypatch):
    """Findings #3 and #4: when a tool task is force-cancelled while its terminal
    event is blocked on a saturated (maxsize=200) queue, the shielded finalize
    must still record a tool-result so the assistant tool_calls message has a
    matching tool-result row, and the abort drain must run concurrently so the
    blocked put is not stranded.
    """
    tool = _FloodingHangTool(flood_count=400)
    executor = ToolExecutor(
        tool_manager=_FloodingHangToolManager(tool),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_flood_cancel",
        root_call_id="agent_root_flood_cancel",
        conversation_id="conv_flood_cancel",
        message_id="msg_flood_cancel",
        cancellation_token=token,
        verbose=True,
    )
    tool_calls = [
        {
            "id": "tool_call_flood_cancel",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"test","blocking":true}'},
        }
    ]

    consumer_paused, release_consumer = asyncio.Event(), asyncio.Event()
    event_queue = None
    run_single_tool = executor._run_single_tool

    async def observe_queue(call, batch):
        nonlocal event_queue
        event_queue = batch.event_queue
        await run_single_tool(call, batch)

    monkeypatch.setattr(executor, "_run_single_tool", observe_queue)

    async def _collect_events():
        events = []
        async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            if event.type == EventType.DELTA and not consumer_paused.is_set():
                consumer_paused.set()
                await release_consumer.wait()
            events.append(event)
        return events

    with (
        patch("agentflow_core.execution.recording.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.agents.tool_executor.enqueue_outbox", new=AsyncMock(return_value="outbox_row_flood")
        ) as enqueue_mock,
    ):
        collect_task = asyncio.create_task(_collect_events())
        try:
            await consumer_paused.wait()
            assert event_queue is not None
            # Hold the real consumer until the real bounded queue is full.
            # Emitting 400 events within 2s was a throughput assumption, not
            # evidence that cancellation actually met backpressure.
            while not event_queue.full():
                await asyncio.sleep(0)
            token.set()
            release_consumer.set()
            events = await asyncio.wait_for(collect_task, timeout=5.0)
        finally:
            release_consumer.set()
            if not collect_task.done():
                collect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await collect_task

    # Every advertised tool_call has a matching tool-result row — the force-cancel
    # did not strand the batch without a result.
    tool_messages = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
    assert [message["tool_call_id"] for message in tool_messages] == ["tool_call_flood_cancel"]
    assert tool.closed.is_set()
    enqueue_mock.assert_awaited_once()
    payload = _outbox_payload(enqueue_mock)
    assert payload["status"] == "cancelled"
    _assert_user_stopped_result(payload["output_data"])

    terminals = [
        event
        for event in events
        if event.call_id == "tool_call_flood_cancel" and event.type in (EventType.END, EventType.ERROR)
    ]
    assert len(terminals) == 1


@pytest.mark.asyncio
async def test_tool_dispatch_failure_before_single_tool_does_not_stall_queue(monkeypatch):
    # The first step of every single-tool dispatch is the root-turn check; failing it fails dispatch before the tool.
    monkeypatch.setattr(
        "agentflow_core.agents.tool_executor.check_current_root_turn",
        Mock(side_effect=RuntimeError("dispatch unavailable")),
    )
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    context = ExecutionContext(
        call_id="agent_root_pre_entry_failure",
        root_call_id="agent_root_pre_entry_failure",
        conversation_history=[],
    )
    tool_calls = [
        {
            "id": "tool_call_pre_entry_failure",
            "type": "function",
            "function": {"name": "search_web", "arguments": '{"query":"first","blocking":true}'},
        }
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    events = await asyncio.wait_for(_collect_events(), timeout=1.0)

    assert any(event.type == EventType.ERROR and event.content["error_type"] == "ToolIncomplete" for event in events)
    tool_messages = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"])["error_type"] == "ToolIncomplete"


class _SelfCancellingSubAgent(SubAgent):
    """Real sub-agent that reproduces the verbose double-terminal race.

    On cancel, a sub-agent's own ``Executable.run`` emits a cancelled terminal
    ``Event.end(call_id=tool_call_id, terminal_outcome=user_stopped)`` and returns. Here
    we drive that ordering deterministically by overriding ``execute_as_tool``:

    1. yield a delta and signal ``started`` so the test holds the parent loop
       mid-execution with the token still clear,
    2. signal ``terminal_emitted`` and yield the self-emitted terminal
       ``Event.end`` — the verbose parent loop forwards this to the client,
    3. expose a post-terminal yield point that must not be consumed.

    The test sets the cancellation token after observing ``terminal_emitted``.
    The parent must treat the child terminal as final and avoid requesting the
    post-terminal event, so cancellation cannot rewrite the result.
    """

    def __init__(self):
        super().__init__(name="self_cancelling_sub", description="self-emits a terminal error on cancel")
        self.started = asyncio.Event()
        self.terminal_emitted = asyncio.Event()
        self.release = asyncio.Event()

    async def execute_as_tool(self, *_args, **kwargs):  # type: ignore[override]
        call_id = kwargs["call_id"]
        parent_call_id = kwargs.get("parent_call_id")
        root_call_id = kwargs.get("root_call_id") or call_id
        yield Event.delta(call_id=call_id, content="working", parent_call_id=parent_call_id, root_call_id=root_call_id)
        self.started.set()
        self.terminal_emitted.set()
        yield Event.end(
            call_id=call_id,
            result={
                "cancelled": True,
                "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
            },
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=EventMetadata(content_type="json").with_terminal_outcome(
                TERMINAL_OUTCOME_USER_STOPPED,
                execution_status="cancelled",
            ),
        )
        # A subsequent event the parent will request via __anext__; by then the
        # test has set the token, so await_with_cancellation cancels this and
        # raises OperationCancelled into the executor's except handler.
        await self.release.wait()
        yield Event.delta(
            call_id=call_id, content="unreached", parent_call_id=parent_call_id, root_call_id=root_call_id
        )


class _SubAgentToolManager(_FakeToolManager):
    def __init__(self, sub_agent: SubAgent):
        self._sub_agent = sub_agent

    def get_tool(self, name):
        if name == self._sub_agent.name:
            return self._sub_agent
        return None


class _ErrorThenBlockedSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="error_then_blocked_sub", description="emits a terminal error before blocking")
        self.terminal_emitted = asyncio.Event()
        self.release = asyncio.Event()

    async def execute_as_tool(self, *_args, **kwargs):  # type: ignore[override]
        call_id = kwargs["call_id"]
        parent_call_id = kwargs.get("parent_call_id")
        root_call_id = kwargs.get("root_call_id") or call_id
        self.terminal_emitted.set()
        yield Event.error(
            call_id=call_id,
            error_message="sub-agent failed before cancel",
            error_type="SubAgentFailed",
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        )
        await self.release.wait()
        yield Event.delta(
            call_id=call_id,
            content="unreached",
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        )


@pytest.mark.asyncio
async def test_verbose_sub_agent_cancel_emits_exactly_one_terminal_end():
    """Regression: a verbose sub-agent-as-tool cancelled mid-execution must
    surface EXACTLY ONE terminal END for its tool_call_id.

    The sub-agent's own ``Executable.run`` emits a terminal
    ``Event.end(call_id=tool_call_id, terminal_outcome=user_stopped)`` which
    verbose mode forwards to the client. The parent must stop consuming that
    runner immediately; a later cancellation token cannot produce a second END
    under the same call id.
    """
    sub = _SelfCancellingSubAgent()
    executor = ToolExecutor(
        tool_manager=_SubAgentToolManager(sub),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_verbose_sub_cancel",
        root_call_id="agent_root_verbose_sub_cancel",
        cancellation_token=token,
        verbose=True,
    )
    tool_calls = [
        {
            "id": "tool_call_verbose_sub_cancel",
            "type": "function",
            "function": {"name": "self_cancelling_sub", "arguments": '{"message":"go"}'},
        }
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    collect_task = asyncio.create_task(_collect_events())
    # The child has emitted its own terminal END and the parent loop has
    # forwarded it; only now does the cancel land, so the parent's NEXT
    # __anext__ is what trips the cancellation path.
    await asyncio.wait_for(sub.terminal_emitted.wait(), timeout=2.0)

    token.set()
    sub.release.set()
    events = await asyncio.wait_for(collect_task, timeout=2.0)

    terminal_ends = [
        event for event in events if event.type == EventType.END and event.call_id == "tool_call_verbose_sub_cancel"
    ]
    assert len(terminal_ends) == 1, (
        f"Expected exactly one terminal END for the tool_call_id, got {len(terminal_ends)}: "
        f"{[e.content for e in terminal_ends]}"
    )
    _assert_user_stopped_result(terminal_ends[0].content["result"])


@pytest.mark.asyncio
async def test_verbose_sub_agent_terminal_error_is_not_rewritten_by_later_cancel():
    sub = _ErrorThenBlockedSubAgent()
    executor = ToolExecutor(
        tool_manager=_SubAgentToolManager(sub),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
    )
    token = asyncio.Event()
    context = ExecutionContext(
        call_id="agent_root_verbose_sub_error_cancel",
        root_call_id="agent_root_verbose_sub_error_cancel",
        cancellation_token=token,
        verbose=True,
    )
    tool_calls = [
        {
            "id": "tool_call_verbose_sub_error_cancel",
            "type": "function",
            "function": {"name": "error_then_blocked_sub", "arguments": '{"message":"go"}'},
        }
    ]

    async def _collect_events():
        return [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    collect_task = asyncio.create_task(_collect_events())
    await asyncio.wait_for(sub.terminal_emitted.wait(), timeout=2.0)

    token.set()
    sub.release.set()
    events = await asyncio.wait_for(collect_task, timeout=2.0)

    terminal_errors = [
        event
        for event in events
        if event.type == EventType.ERROR and event.call_id == "tool_call_verbose_sub_error_cancel"
    ]
    terminal_ends = [
        event
        for event in events
        if event.type == EventType.END and event.call_id == "tool_call_verbose_sub_error_cancel"
    ]
    assert len(terminal_errors) == 1
    assert terminal_errors[0].content["error_type"] == "SubAgentFailed"
    assert terminal_ends == []


class _RecheckSession:
    async def __aenter__(self) -> "_RecheckSession":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


@contextlib.asynccontextmanager
async def _noop_execution_guard(**_kwargs):
    yield


class _RecheckDb:
    """The pre-dispatch authority recheck opens one shared session on the DB."""

    def async_session_factory(self) -> _RecheckSession:
        return _RecheckSession()


@pytest.fixture(autouse=True)
def _active_tool_assignment_authority(monkeypatch):
    monkeypatch.setattr("agentflow_core.agents.tool_executor.get_database", AsyncMock(return_value=_RecheckDb()))
    monkeypatch.setattr("agentflow_core.agents.tool_executor.execution_guard", _noop_execution_guard)
    monkeypatch.setattr("agentflow_core.agents.tool_executor.execution_start_guard", _noop_execution_guard)
    monkeypatch.setattr("agentflow_core.agents.tool_executor.require_active_agent_tools", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "agentflow_core.agents.tool_executor.require_active_sub_agent_relationships",
        AsyncMock(return_value=None),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch_failure", [False, True])
async def test_slow_consumer_receives_terminal_failure_and_batch_does_not_stall(monkeypatch, dispatch_failure):
    """Saturated progress cannot hide a terminal dispatch failure or wedge successful completion."""
    real_queue = asyncio.Queue
    sentinel_attempted = asyncio.Event()

    class ObservedQueue(real_queue):
        def put_nowait(self, item):
            if item is None:
                sentinel_attempted.set()
            return super().put_nowait(item)

    monkeypatch.setattr("agentflow_core.agents.tool_executor.asyncio.Queue", ObservedQueue)
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(), memory_manager=_FakeMemoryManager(), agent_name="MainAgent"
    )
    context = ExecutionContext(call_id="root-full-success", root_call_id="root-full-success")
    release = asyncio.Event()

    async def run_tool(call, batch):
        await batch.event_queue.put(Event.delta(call_id=call["id"], content="first", seq=context.next_seq()))
        await release.wait()
        for index in range(200):
            batch.event_queue.put_nowait(Event.delta(call_id=call["id"], content=str(index), seq=context.next_seq()))
        if dispatch_failure:
            raise RuntimeError("dispatch runner unavailable")
        batch.tool_results[call["id"]] = {"tool_name": "search_web", "result": {"ok": True}, "success": True}

    monkeypatch.setattr(executor, "_run_single_tool", run_tool)
    stream = executor.execute(
        tool_calls=[{"id": "full-success", "type": "function", "function": {"name": "search_web", "arguments": "{}"}}],
        context=context,
    )
    assert (await anext(stream)).content == "first"
    release.set()
    await asyncio.wait_for(sentinel_attempted.wait(), timeout=1)
    try:
        remaining = await asyncio.wait_for(_collect_stream(stream), timeout=1)
        assert [event.content for event in remaining if event.type == EventType.DELTA] == [
            str(index) for index in range(200)
        ]
        terminals = [event for event in remaining if event.type in (EventType.END, EventType.ERROR)]
        tool_results = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
        result = json.loads(tool_results[0]["content"])
        if dispatch_failure:
            assert len(terminals) == 1 and terminals[0].type == EventType.ERROR
            assert terminals[0].call_id == "full-success"
            assert result["terminal_outcome"] == "incomplete"
        else:
            assert terminals == []
            assert result == {"ok": True}
    finally:
        await stream.aclose()


async def _collect_stream(stream):
    return [event async for event in stream]
