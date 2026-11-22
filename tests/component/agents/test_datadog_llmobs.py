import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel
import pytest

from framework.agents.tool_executor import ToolExecutor
from framework.cancellation import OperationCancelled
from framework.context.tool_context import clear_context
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import ExecutionType
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    Executable,
    ExecutionContext,
)
from framework.observability.llmobs import _llmobs_enabled, sanitize_llmobs_value
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


class _FakeSpan:
    def __init__(self):
        self.error = 0
        self.tags: dict[str, object] = {}
        self.metrics: dict[str, float] = {}

    def set_tag(self, key: str, value: object) -> None:
        self.tags[key] = value

    def set_tags(self, tags: dict[str, object]) -> None:
        # Mirror ddtrace.Span.set_tags: fan out to set_tag for each pair.
        for key, value in tags.items():
            self.set_tag(key, value)

    def set_metric(self, key: str, value: float) -> None:
        self.metrics[key] = value


class _FakeSpanCM:
    def __init__(self, span: _FakeSpan):
        self.span = span
        self.exited = False

    def __enter__(self) -> _FakeSpan:
        return self.span

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # noqa: ARG002
        self.exited = True


class _FakeLLMObsHandle:
    def __init__(self, kind: str, kwargs: dict[str, object]):
        self.kind = kind
        self.kwargs = kwargs
        self.span = _FakeSpan()
        self.closed = False
        self.closed_snapshot: dict[str, object] | None = None

    def close(self, _exc_info=None):  # noqa: ANN001
        if not self.closed:
            self.closed = True
            self.closed_snapshot = {"error": self.span.error, "tags": dict(self.span.tags)}


class _FailingCloseLLMObsHandle(_FakeLLMObsHandle):
    def close(self, _exc_info=None):  # noqa: ANN001
        if not self.closed:
            self.closed = True
            self.closed_snapshot = {"error": self.span.error, "tags": dict(self.span.tags)}
        raise RuntimeError("llmobs close failed")


class _FakeMemoryManager:
    async def manage_conversation_history(self, history, **_kwargs):  # noqa: ANN001
        return history


class _FakeTool:
    name = "search_web"
    auth = None
    supports_async = False
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "search_web"
    description = None
    source_type = None
    role = ExecutionType.TOOL

    def get_display_metadata(self):
        return {}

    async def run(self, **kwargs):  # noqa: ANN003
        yield Event.end(
            call_id=kwargs["call_id"],
            result={
                "secret_value": "top-secret-value",
                "nested": {"password": "hunter2", "payload": "x" * 5000},
            },
        )


class _FailingTool(_FakeTool):
    name = "failing_tool"
    label = "failing_tool"

    async def run(self, **kwargs):  # noqa: ANN003
        yield Event.error(
            call_id=kwargs["call_id"],
            error_type="ToolError",
            error_message="authorization=Bearer super-secret",
        )


class _CancelledTool:
    name = "cancel_me"
    auth = None
    supports_async = False
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "cancel_me"
    description = None
    source_type = None
    role = ExecutionType.TOOL

    def get_display_metadata(self):
        return {}

    async def run(self, **kwargs):  # noqa: ANN003
        if False:  # pragma: no cover
            yield Event.delta(call_id=kwargs["call_id"], content=None)
        raise OperationCancelled(kwargs["call_id"])


class _FakeToolManager:
    def __init__(self, tools: dict[str, object]):
        self.tools = tools

    def resolve_tool_name(self, name):
        return name

    def get_tool(self, name):
        return self.tools.get(name)

    def has_approval_override(self, _tool_name: str) -> bool:
        return False

    def get_approval_override(self, _tool_name: str):
        return None

    def get_locked_arguments(self, _tool_name: str) -> dict:
        return {}

    def has_execution_timeout_override(self, _tool_name: str) -> bool:
        return False

    def get_execution_timeout_override(self, _tool_name: str) -> float:
        raise KeyError(_tool_name)


class _RootExecutable(Executable):
    _role = ExecutionType.AGENT

    def __init__(self):
        super().__init__(name="RootAgent")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # noqa: ARG002
        yield Event.delta(call_id=context.call_id, content="root-result")


class _FailedTerminalExecutable(Executable):
    _role = ExecutionType.AGENT

    def __init__(self):
        super().__init__(name="FailedTerminalAgent")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # noqa: ARG002
        yield Event.end(
            call_id=context.call_id,
            result={"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE},
            metadata=EventMetadata(content_type="json").with_terminal_outcome(
                TERMINAL_OUTCOME_INCOMPLETE,
                execution_status="failed",
            ),
        )


class _DummyMetrics:
    def histogram(self, *_args, **_kwargs):
        return None

    def increment(self, *_args, **_kwargs):
        return None


def _complete_execution_part_payload(enqueue_mock: AsyncMock) -> dict[str, object]:
    handler, payload = enqueue_mock.await_args.args
    assert handler == HANDLER_COMPLETE_EXECUTION_PART
    return payload


def test_llmobs_enabled_accepts_on(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "on")

    assert _llmobs_enabled()


@pytest.mark.asyncio
async def test_sanitize_llmobs_value_redacts_sensitive_keys_and_truncates_strings():
    payload = {
        "api_key": "secret-123",
        "nested": {"password": "hunter2"},
        "session_id": "keep-me",
        "notes": "x" * 5000,
        "items": list(range(30)),
    }

    sanitized = sanitize_llmobs_value(payload, max_string=1000)

    assert sanitized["api_key"] == "[REDACTED]"
    assert sanitized["nested"]["password"] == "[REDACTED]"
    assert sanitized["session_id"] == "keep-me"
    assert len(sanitized["notes"]) < len(payload["notes"])
    assert sanitized["items"][-1] == "<truncated 5 items>"


@pytest.mark.asyncio
async def test_root_execution_attaches_context_tags_and_starts_llmobs_workflow():
    executable = _RootExecutable()
    cancel_token = asyncio.Event()

    fake_llmobs_calls: list[tuple[str, dict[str, object]]] = []
    annotate_calls: list[dict[str, object]] = []
    apm_calls: list[dict[str, object]] = []
    fake_span = _FakeSpan()

    def fake_start_span(name, service=None, resource=None, span_type=None, tags=None):  # noqa: ANN001
        apm_calls.append(
            {
                "name": name,
                "service": service,
                "resource": resource,
                "span_type": span_type,
                "tags": dict(tags or {}),
            }
        )
        return _FakeSpanCM(fake_span)

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        fake_llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    set_full_context_fixture("bearer-token", "tenant-123", canonical_test_user_id("user-456"))
    try:
        with (
            patch("framework.observability.tracing.start_span", new=fake_start_span),
            patch("framework.observability.llmobs.start_llmobs_span", new=fake_start_llmobs_span),
            patch("framework.observability.llmobs.annotate_llmobs_span", new=fake_annotate_llmobs_span),
            patch("framework.observability.metrics.MetricsClient.get", new=lambda: _DummyMetrics()),
        ):
            events = [
                event
                async for event in executable.run(
                    "hello",
                    conversation_id="conv-123",
                    message_id="msg-456",
                    cancellation_token=cancel_token,
                    request_context=RuntimeContext(
                        memory_enabled=True, user_name="Test User", user_email="test@example.com"
                    ),
                )
            ]
    finally:
        clear_context()

    assert any(event.type == EventType.END for event in events)
    assert len(apm_calls) == 1
    apm_tags = apm_calls[0]["tags"]
    assert apm_tags["conversation_id"] == "conv-123"
    assert apm_tags["session_id"] == "conv-123"
    assert apm_tags["tenant_id"] == "tenant-123"
    assert apm_tags["user_id"] == canonical_test_user_id("user-456")
    assert apm_tags["user_name"] == "Test User"
    assert apm_tags["user_email"] == "test@example.com"

    assert fake_llmobs_calls[0][0] == "workflow"
    assert fake_llmobs_calls[0][1]["session_id"] == "conv-123"
    assert fake_llmobs_calls[0][1]["ml_app"] == "RootAgent"
    assert annotate_calls
    assert annotate_calls[-1]["tags"]["tenant_id"] == "tenant-123"
    assert annotate_calls[-1]["tags"]["user_id"] == canonical_test_user_id("user-456")
    assert annotate_calls[-1]["tags"]["conversation_id"] == "conv-123"


@pytest.mark.asyncio
async def test_executable_failed_terminal_marks_native_workflow_span_error():
    """A failed END contract marks the owned workflow span before it closes."""
    executable = _FailedTerminalExecutable()
    handles: list[_FakeLLMObsHandle] = []
    fake_apm_span = _FakeSpan()

    def fake_start_span(name, service=None, resource=None, span_type=None, tags=None):  # noqa: ANN001
        return _FakeSpanCM(fake_apm_span)

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    with (
        patch("framework.observability.tracing.start_span", new=fake_start_span),
        patch("framework.observability.llmobs.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.metrics.MetricsClient.get", new=lambda: _DummyMetrics()),
    ):
        events = [event async for event in executable.run("hello")]

    assert any(event.type == EventType.END for event in events)
    assert handles and handles[0].closed_snapshot == {"error": 1, "tags": {}}
    assert handles[0].closed


@pytest.mark.asyncio
async def test_tool_executor_sanitizes_tool_annotations_on_success():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"search_web": _FakeTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root",
        root_call_id="agent-root",
        conversation_id="conv-789",
        message_id="msg-789",
    )
    tool_calls = [
        {
            "id": "tool-call-1",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","secret_value":"top-secret-value","blocking":true}',
            },
        }
    ]

    llmobs_calls: list[tuple[str, dict[str, object]]] = []
    annotate_calls: list[dict[str, object]] = []
    background_tasks: list[asyncio.Task[object]] = []
    handles: list[_FakeLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    def fake_fire_and_forget(coro, **kwargs):  # noqa: ANN001
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.fire_and_forget", new=fake_fire_and_forget),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox-row-success"),
        ),
    ):
        _ = [event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")]

    if background_tasks:
        await asyncio.gather(*background_tasks)

    assert llmobs_calls[0][0] == "tool"
    assert llmobs_calls[0][1]["session_id"] == "conv-789"
    assert handles and handles[0].closed_snapshot == {"error": 0, "tags": {}}

    input_call = next(call for call in annotate_calls if "input_data" in call)
    assert input_call["input_data"]["arguments"]["secret_value"] == "[REDACTED]"
    assert input_call["input_data"]["arguments"]["query"] == "test"

    output_call = next(call for call in annotate_calls if "output_data" in call)
    output_data = output_call["output_data"]
    assert output_data["status"] == "completed"
    assert output_data["result"]["secret_value"] == "[REDACTED]"
    assert output_data["result"]["nested"]["password"] == "[REDACTED]"
    assert len(output_data["result"]["nested"]["payload"]) < 5000


@pytest.mark.asyncio
async def test_tool_executor_failure_marks_native_span_and_redacts_diagnostics():
    """A caught tool ERROR marks only the tool span with bounded diagnostics."""
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"failing_tool": _FailingTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root-failure",
        root_call_id="agent-root-failure",
        verbose=True,
        conversation_id="conv-failure",
        message_id="msg-failure",
    )
    tool_calls = [
        {
            "id": "tool-call-failure",
            "type": "function",
            "function": {"name": "failing_tool", "arguments": '{"query":"test"}'},
        }
    ]
    handles: list[_FakeLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span"),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox-row-failure"),
        ),
    ):
        events = [
            event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")
        ]

    assert any(event.type == EventType.ERROR for event in events)
    assert handles and handles[0].closed_snapshot == {
        "error": 1,
        "tags": {
            "error.type": "ToolError",
            "error.message": "authorization=[REDACTED]",
        },
    }
    assert handles[0].closed


@pytest.mark.asyncio
async def test_tool_executor_keeps_failed_native_status_when_persistence_is_cancelled():
    """Cleanup cancellation cannot erase a failure already owned by the tool."""
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"failing_tool": _FailingTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root-failure-cancelled-persistence",
        root_call_id="agent-root-failure-cancelled-persistence",
        verbose=True,
        conversation_id="conv-failure-cancelled-persistence",
        message_id="msg-failure-cancelled-persistence",
    )
    tool_calls = [
        {
            "id": "tool-call-failure-cancelled-persistence",
            "type": "function",
            "function": {"name": "failing_tool", "arguments": '{"query":"test"}'},
        }
    ]
    handles: list[_FakeLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span"),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ) as enqueue_mock,
    ):
        _ = [
            event
            async for event in executor.execute(
                tool_calls=tool_calls,
                context=execution_context,
                content="hi",
            )
        ]

    enqueue_mock.assert_awaited_once()
    assert handles and handles[0].closed_snapshot == {
        "error": 1,
        "tags": {
            "error.type": "ToolError",
            "error.message": "authorization=[REDACTED]",
        },
    }


@pytest.mark.asyncio
async def test_tool_executor_llmobs_close_failure_does_not_wedge_completion():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"search_web": _FakeTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root",
        root_call_id="agent-root",
        conversation_id="conv-close-fail",
        message_id="msg-close-fail",
    )
    tool_calls = [
        {
            "id": "tool-call-close-fail",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]
    handles: list[_FailingCloseLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        handle = _FailingCloseLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span"),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("framework.agents.tool_executor.enqueue_outbox", new=AsyncMock()),
    ):

        async def _collect_events() -> list[Event]:
            return [
                event
                async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")
            ]

        await asyncio.wait_for(_collect_events(), timeout=2)

    assert handles and handles[0].closed
    assert any(
        message.get("tool_call_id") == "tool-call-close-fail"
        for message in execution_context.conversation_history
        if isinstance(message, dict)
    )


@pytest.mark.asyncio
async def test_tool_executor_annotations_cancelled_tools_safely():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"cancel_me": _CancelledTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root-2",
        root_call_id="agent-root-2",
        conversation_id="conv-790",
        message_id="msg-790",
    )
    tool_calls = [
        {
            "id": "tool-call-2",
            "type": "function",
            "function": {
                "name": "cancel_me",
                "arguments": '{"blocking":true}',
            },
        }
    ]

    llmobs_calls: list[tuple[str, dict[str, object]]] = []
    annotate_calls: list[dict[str, object]] = []
    background_tasks: list[asyncio.Task[object]] = []
    handles: list[_FakeLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    def fake_fire_and_forget(coro, **_kwargs):  # noqa: ANN001
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.fire_and_forget", new=fake_fire_and_forget),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox-row"),
        ) as enqueue_mock,
    ):
        events = [
            event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")
        ]

    if background_tasks:
        await asyncio.gather(*background_tasks)

    assert any(
        event.type == EventType.END
        and isinstance(event.content, dict)
        and event.content.get("result", {}).get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for event in events
    )
    assert llmobs_calls[0][0] == "tool"
    assert handles and handles[0].closed_snapshot == {"error": 0, "tags": {}}
    output_call = next(call for call in annotate_calls if "output_data" in call)
    output_data = output_call["output_data"]
    assert output_data["status"] == "cancelled"
    assert output_data["result"]["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
    enqueue_mock.assert_awaited_once()
    payload = _complete_execution_part_payload(enqueue_mock)
    assert payload["status"] == "cancelled"


# ---------------------------------------------------------------------------
# Sub-agent uses "agent" span kind instead of "tool"
# ---------------------------------------------------------------------------


class _FakeSubAgentArgs(BaseModel):
    query: str
    blocking: bool = True


class _FakeSubAgent:
    """Minimal sub-agent stub for testing."""

    config = SimpleNamespace(available=True)

    name = "delegate_agent"
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "delegate_agent"
    description = None
    source_type = None
    requires_approval = False
    approval_config = None
    auth = None
    supports_async = False
    args_schema = _FakeSubAgentArgs
    control_field_names = frozenset({"blocking"})
    # ToolExecutor now discriminates sub-agents from tools by role.
    role = ExecutionType.SUB_AGENT
    _db_agent_id = "sub-agent-db-id"

    def get_display_metadata(self):
        return {}

    def _extract_message_from_tool_input(self, raw_args: str) -> str:
        return raw_args

    def execute_as_tool(self, **kwargs):  # noqa: ANN003
        async def _events():
            yield Event.end(
                call_id=kwargs["call_id"],
                result={"answer": "delegated response"},
            )

        return _events()


@pytest.mark.asyncio
async def test_tool_executor_sub_agent_uses_agent_span_kind():
    """When a tool call targets a sub-agent, the LLMObs span kind should be 'agent', not 'tool'."""
    sub_agent = _FakeSubAgent()
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"delegate_agent": sub_agent}),
        memory_manager=_FakeMemoryManager(),
        agent_name="ParentAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root-sa",
        root_call_id="agent-root-sa",
        conversation_id="conv-sa-test",
        message_id="msg-sa-test",
    )
    tool_calls = [
        {
            "id": "tc-sa-1",
            "type": "function",
            "function": {
                "name": "delegate_agent",
                "arguments": '{"query":"hello","blocking":true}',
            },
        }
    ]

    llmobs_calls: list[tuple[str, dict[str, object]]] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        pass

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("framework.agents.tool_executor.enqueue_outbox", new=AsyncMock()),
        patch("framework.services.execution_service.ExecutionService.record_delegated_query", new=AsyncMock()),
        patch(
            "framework.services.conversation_service.ConversationService.get_sub_agent_history",
            new=AsyncMock(return_value=[]),
        ),
    ):
        events = [
            event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")
        ]

    # The first LLMObs span should use kind="agent" for a sub-agent
    assert llmobs_calls, f"Expected at least one LLMObs span, got events: {events!r}"
    assert llmobs_calls[0][0] == "agent", f"Expected span kind 'agent' for sub-agent, got '{llmobs_calls[0][0]}'"


# ---------------------------------------------------------------------------
# Regular tool still uses "tool" span kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_executor_regular_tool_uses_tool_span_kind():
    """When a tool call targets a regular tool (not sub-agent), the LLMObs span kind should be 'tool'."""
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"search_web": _FakeTool()}),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    execution_context = ExecutionContext(
        call_id="agent-root-rt",
        root_call_id="agent-root-rt",
        conversation_id="conv-rt-test",
        message_id="msg-rt-test",
    )
    tool_calls = [
        {
            "id": "tc-rt-1",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"test","blocking":true}',
            },
        }
    ]

    llmobs_calls: list[tuple[str, dict[str, object]]] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        pass

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("framework.agents.tool_executor.enqueue_outbox", new=AsyncMock()),
    ):
        _ = [event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")]

    assert llmobs_calls, "Expected at least one LLMObs span"
    assert llmobs_calls[0][0] == "tool", f"Expected span kind 'tool' for regular tool, got '{llmobs_calls[0][0]}'"


# ---------------------------------------------------------------------------
# build_prompt_metadata operation parameter
# ---------------------------------------------------------------------------


def test_build_prompt_metadata_uses_operation_parameter():
    """build_prompt_metadata should embed the operation name in the prompt ID."""
    from framework.observability.llmobs import build_prompt_metadata

    meta_default = build_prompt_metadata(
        messages=[{"role": "user", "content": "hello"}],
        model="openai/gpt-5.4",
        stream=True,
        tool_choice=None,
        tool_count=0,
        reasoning_effort=None,
        reasoning_summary=None,
    )
    assert meta_default["id"] == "agentflow.litellm_service.create_response"

    meta_custom = build_prompt_metadata(
        messages=[{"role": "user", "content": "hello"}],
        model="openai/gpt-5.4",
        stream=True,
        tool_choice=None,
        tool_count=0,
        reasoning_effort=None,
        reasoning_summary=None,
        operation="create_chat_completion",
    )
    assert meta_custom["id"] == "agentflow.litellm_service.create_chat_completion"


def test_build_prompt_metadata_captures_string_system_content(monkeypatch):
    """The system message content is a plain string, so prompt tracking captures
    it (the cache-breakpoint sidecar is carried separately, not on content)."""
    import framework.observability.llmobs as llmobs_module

    monkeypatch.setattr(llmobs_module, "llmobs_capture_content_enabled", lambda: True)

    meta = llmobs_module.build_prompt_metadata(
        messages=[
            {"role": "system", "content": "BASE PROMPT\n\n<current_user>\nName: Ada\n</current_user>"},
            {"role": "user", "content": "hi"},
        ],
        model="anthropic/claude-sonnet-4-5-20250929",
        stream=False,
        tool_choice=None,
        tool_count=0,
        reasoning_effort=None,
        reasoning_summary=None,
    )
    template = json.loads(meta["chat_template"])
    assert template["system_messages"] == ["BASE PROMPT\n\n<current_user>\nName: Ada\n</current_user>"]


# ---------------------------------------------------------------------------
# CapabilityMixin: plan(), retrieve(), reflect() LLMObs span tests
# ---------------------------------------------------------------------------


class _FakeCapabilityTool:
    """Minimal tool stub that yields a single END event."""

    def __init__(self, name: str):
        self.name = name
        self.calls: list[dict[str, object]] = []

    async def run(self, **kwargs):  # noqa: ANN003
        self.calls.append(kwargs)
        yield Event.end(call_id=kwargs.get("call_id", "test"), result={"status": "ok"})


class _FailingCapabilityTool(_FakeCapabilityTool):
    error_type = "ReflectionToolError"
    metadata = None

    async def run(self, **kwargs):  # noqa: ANN003
        self.calls.append(kwargs)
        yield Event.error(
            call_id=kwargs.get("call_id", "test"),
            error_type=self.error_type,
            error_message="authorization=Bearer super-secret",
            metadata=self.metadata,
        )


class _FakeCapabilityToolManager:
    """ToolManager stub that returns capability tools by name."""

    def __init__(self, tools: dict[str, object]):
        self._tools = tools

    def get_tool(self, name: str):
        return self._tools.get(name)


class _CapabilityMixinHost:
    """Minimal host class that binds Agent capability methods with required attributes."""

    def __init__(self):
        from framework.agents.agent import Agent

        self.name = "TestAgent"
        self.config = SimpleNamespace(reflection_model="openai/gpt-5.4-mini", reflection_criteria=None)
        self._registered_knowledge_bases: list[str] = []
        self.reflection_tool = _FakeCapabilityTool("reflection")
        self.tool_manager = _FakeCapabilityToolManager(
            {
                "reflection": self.reflection_tool,
            }
        )
        # Dynamically bind Agent capability methods to this instance
        for method_name in ("reflect", "_run_reflection_tool"):
            import types

            method = getattr(Agent, method_name)
            setattr(self, method_name, types.MethodType(method, self))

    def _ensure_initialized(self):
        pass

    def list_tools(self):
        return list(self.tool_manager._tools.keys())


@pytest.mark.asyncio
async def test_reflect_creates_task_llmobs_span():
    host = _CapabilityMixinHost()

    llmobs_calls: list[tuple[str, dict[str, object]]] = []
    annotate_calls: list[dict[str, object]] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    with (
        patch("framework.agents.agent.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.agent.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("tools.internal.reflection.get_reflection_tool", return_value=host.reflection_tool),
    ):
        events = [
            event
            async for event in host.reflect(
                response="Here is my answer",
                original_query="What is the meaning of life?",
                conversation_id="conv-refl",
            )
        ]

    assert events, "Expected at least one event from reflect()"
    assert llmobs_calls, "Expected at least one LLMObs span"
    assert llmobs_calls[0][0] == "task", f"Expected span kind 'task' for reflect, got '{llmobs_calls[0][0]}'"
    assert llmobs_calls[0][1]["name"] == "agent.reflect"
    assert llmobs_calls[0][1]["session_id"] == "conv-refl"
    tool_input = json.loads(host.reflection_tool.calls[0]["input"])
    assert tool_input["reflection_model"] == "openai/gpt-5.4-mini"
    completed_annotations = [c for c in annotate_calls if c.get("tags", {}).get("status") == "completed"]
    assert completed_annotations, "Expected a completion annotation with status=completed"
    assert completed_annotations[0]["tags"]["capability"] == "reflection"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "failed_metadata", "expected_error"),
    [("ReflectionToolError", False, 1), ("CancelledError", True, 1), ("CancelledError", False, 0)],
)
async def test_reflect_error_event_marks_native_task_span_error(error_type, failed_metadata, expected_error):
    host = _CapabilityMixinHost()
    host.reflection_tool = _FailingCapabilityTool("reflection")
    host.reflection_tool.error_type = error_type
    if failed_metadata:
        host.reflection_tool.metadata = EventMetadata(content_type="json").with_terminal_outcome(
            TERMINAL_OUTCOME_INCOMPLETE, execution_status="failed"
        )
    host.tool_manager = _FakeCapabilityToolManager({"reflection": host.reflection_tool})
    handles: list[_FakeLLMObsHandle] = []

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        handle = _FakeLLMObsHandle(kind, dict(kwargs))
        handles.append(handle)
        return handle

    with (
        patch("framework.agents.agent.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.agent.annotate_llmobs_span"),
        patch("tools.internal.reflection.get_reflection_tool", return_value=host.reflection_tool),
    ):
        events = [
            event
            async for event in host.reflect(
                response="Here is my answer",
                original_query="What is the meaning of life?",
                conversation_id="conv-refl-error",
            )
        ]

    assert events and events[0].type == EventType.ERROR
    assert handles and handles[0].closed_snapshot == {
        "error": expected_error,
        "tags": {
            "error.type": error_type,
            "error.message": "authorization=[REDACTED]",
        }
        if expected_error
        else {},
    }


# ---------------------------------------------------------------------------
# _wrap_stream_with_metrics: operation label passthrough
# ---------------------------------------------------------------------------


def test_wrap_stream_with_metrics_defaults_to_responses_api_operation():
    """_wrap_stream_with_metrics should default llmobs_operation to 'responses_api'."""
    import inspect

    from framework.llm.litellm_service import LiteLLMService

    sig = inspect.signature(LiteLLMService._wrap_stream_with_metrics)
    param = sig.parameters.get("llmobs_operation")
    assert param is not None, "Expected llmobs_operation parameter"
    assert param.default == "responses_api", f"Expected default 'responses_api', got '{param.default}'"
