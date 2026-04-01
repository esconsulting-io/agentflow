import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.tool_executor import ToolExecutor
from framework.cancellation import OperationCancelled
from framework.context.tool_context import clear_context, set_full_context
from framework.models.enums import ExecutionType
from framework.models.executable import (
    Event,
    EventType,
    Executable,
    ExecutionContext,
    sanitize_llmobs_value,
)


class _FakeSpan:
    def __init__(self):
        self.tags: dict[str, object] = {}
        self.metrics: dict[str, float] = {}

    def set_tag(self, key: str, value: object) -> None:
        self.tags[key] = value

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

    def close(self, _exc_info=None):  # noqa: ANN001
        self.closed = True


class _FakeMemoryManager:
    async def manage_conversation_history(self, history, **_kwargs):  # noqa: ANN001
        return history


class _FakeTool:
    name = "search_web"
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "search_web"
    description = None
    source_type = None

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


class _CancelledTool:
    name = "cancel_me"
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "cancel_me"
    description = None
    source_type = None

    def get_display_metadata(self):
        return {}

    async def run(self, **kwargs):  # noqa: ANN003
        if False:  # pragma: no cover
            yield Event.delta(call_id=kwargs["call_id"], content=None)
        raise OperationCancelled(kwargs["call_id"])


class _FakeToolManager:
    def __init__(self, tools: dict[str, object]):
        self.tools = tools

    def get_tool(self, name):
        return self.tools.get(name)


class _RootExecutable(Executable):
    _role = ExecutionType.AGENT

    def __init__(self):
        super().__init__(name="RootAgent")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # noqa: ARG002
        yield Event.delta(call_id=context.call_id, content="root-result")


class _DummyMetrics:
    def histogram(self, *_args, **_kwargs):
        return None

    def increment(self, *_args, **_kwargs):
        return None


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

    set_full_context("bearer-token", "tenant-123", "user-456")
    try:
        with (
            patch("framework.observability.tracing.start_span", new=fake_start_span),
            patch("framework.models.executable.start_llmobs_span", new=fake_start_llmobs_span),
            patch("framework.models.executable.annotate_llmobs_span", new=fake_annotate_llmobs_span),
            patch("framework.observability.metrics.MetricsClient.get", new=lambda: _DummyMetrics()),
        ):
            events = [
                event
                async for event in executable.run(
                    "hello",
                    conversation_id="conv-123",
                    message_id="msg-456",
                    cancellation_token=cancel_token,
                    request_context={"user_name": "Test User", "user_email": "test@example.com"},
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
    assert apm_tags["user_id"] == "user-456"
    assert apm_tags["user_name"] == "Test User"
    assert apm_tags["user_email"] == "test@example.com"

    assert fake_llmobs_calls[0][0] == "workflow"
    assert fake_llmobs_calls[0][1]["session_id"] == "conv-123"
    assert fake_llmobs_calls[0][1]["ml_app"] == "RootAgent"
    assert annotate_calls
    assert annotate_calls[-1]["tags"]["tenant_id"] == "tenant-123"
    assert annotate_calls[-1]["tags"]["user_id"] == "user-456"
    assert annotate_calls[-1]["tags"]["conversation_id"] == "conv-123"


@pytest.mark.asyncio
async def test_tool_executor_sanitizes_tool_annotations_on_success():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"search_web": _FakeTool()}),
        sub_agents={},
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

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.cache_large_result", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("framework.services.execution_service.ExecutionService.complete_execution_part", new=AsyncMock()),
    ):
        _ = [event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")]

    assert llmobs_calls[0][0] == "tool"
    assert llmobs_calls[0][1]["session_id"] == "conv-789"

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
async def test_tool_executor_annotations_cancelled_tools_safely():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager({"cancel_me": _CancelledTool()}),
        sub_agents={},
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

    def fake_start_llmobs_span(kind, **kwargs):  # noqa: ANN001
        llmobs_calls.append((kind, dict(kwargs)))
        return _FakeLLMObsHandle(kind, dict(kwargs))

    def fake_annotate_llmobs_span(**kwargs):  # noqa: ANN003
        annotate_calls.append(dict(kwargs))

    with (
        patch("framework.agents.tool_executor.start_llmobs_span", new=fake_start_llmobs_span),
        patch("framework.agents.tool_executor.annotate_llmobs_span", new=fake_annotate_llmobs_span),
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.services.execution_service.ExecutionService.complete_execution_part", new=AsyncMock()
        ) as complete_part,
    ):
        events = [
            event async for event in executor.execute(tool_calls=tool_calls, context=execution_context, content="hi")
        ]

    assert any(event.type == EventType.ERROR for event in events)
    assert llmobs_calls[0][0] == "tool"
    output_call = next(call for call in annotate_calls if "output_data" in call)
    output_data = output_call["output_data"]
    assert output_data["status"] == "cancelled"
    assert output_data["result"]["error_type"] == "OperationCancelled"
    assert output_data["result"]["error_message"]
    complete_kwargs = complete_part.await_args.kwargs
    assert complete_kwargs["status"] == "cancelled"
