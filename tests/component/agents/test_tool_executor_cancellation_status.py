import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.tool_executor import ToolExecutor
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART


class _FakeMemoryManager:
    async def manage_conversation_history(self, history, **_kwargs):
        return history


class _FakeTool:
    name = "search_web"
    role = ExecutionType.TOOL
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


class _FakeToolManager:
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


@pytest.mark.asyncio
async def test_non_blocking_tool_marked_cancelled_when_root_cancelled():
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
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_1"),
        ) as enqueue_mock,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    await asyncio.sleep(0)

    enqueue_mock.assert_awaited_once()
    payload = _outbox_payload(enqueue_mock)
    assert payload["part_id"] == "tool_call_1"
    assert payload["status"] == "cancelled"
    assert payload["seq"] is not None


@pytest.mark.asyncio
async def test_non_blocking_tool_returns_queued_handle_for_worker_processing():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
        agent_id="agent_db_1",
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
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)) as create_job_mock,
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch(
            "framework.services.execution_service.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ) as start_part,
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_2"),
        ) as enqueue_mock,
    ):
        events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="hi")]

    metadata = create_job_mock.await_args.kwargs["metadata"]
    assert metadata.config["operation"] == "tool_async"
    assert metadata.config["agent_id"] == "agent_db_1"
    assert metadata.config["tool_call_id"] == "tool_call_2"
    assert metadata.config["raw_args"] == '{"query":"test","blocking":false}'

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
            "task_id": "tool_tool_call_2",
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
            "framework.services.execution_service.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ),
        patch(
            "framework.agents.tool_executor.enqueue_outbox",
            new=AsyncMock(return_value="outbox_row_3"),
        ) as enqueue_mock,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

        # Allow fire-and-forget background tasks to complete.
        await asyncio.sleep(0)

    payload = _outbox_payload(enqueue_mock)
    assert payload["part_id"] == "tool_call_3"
    assert payload["status"] == "cancelled"
    # OperationCancelled is caught as an exception — the error result dict is persisted
    # as output_data (not the synthetic {"cancelled": True} which only applies when
    # the cancellation token is set but the result itself isn't an OperationCancelled).
    assert payload["output_data"]["error_type"] == "OperationCancelled"
