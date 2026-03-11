import asyncio
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

# Optional dependency used by artifact parsing; not needed for this unit test.
sys.modules.setdefault("xmltodict", types.SimpleNamespace())

from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import EventType, ExecutionContext


class _FakeMemoryManager:
    async def manage_conversation_history(self, history, **kwargs):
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


class _FakeToolManager:
    def get_tool(self, name):
        if name == "search_web":
            return _FakeTool()
        return None


@pytest.mark.asyncio
async def test_non_blocking_tool_marked_cancelled_when_root_cancelled():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        sub_agents={},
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
        patch("framework.services.execution_service.ExecutionService.complete_execution_part", new=AsyncMock()) as complete_part,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    complete_part.assert_awaited_once()
    kwargs = complete_part.await_args.kwargs
    assert kwargs["part_id"] == "tool_call_1"
    assert kwargs["status"] == "cancelled"
    assert kwargs["seq"] is not None


@pytest.mark.asyncio
async def test_non_blocking_tool_returns_queued_handle_for_worker_processing():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        sub_agents={},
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
            "framework.services.execution_service.ExecutionService.complete_execution_part",
            new=AsyncMock(),
        ) as complete_part,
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
    complete_part.assert_not_awaited()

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
