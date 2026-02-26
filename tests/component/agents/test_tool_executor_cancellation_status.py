import asyncio
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

# Optional dependency used by artifact parsing; not needed for this unit test.
sys.modules.setdefault("xmltodict", types.SimpleNamespace())

from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import ExecutionContext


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

    async def _noop_background(*args, **kwargs):
        return None

    with (
        patch("framework.agents.tool_executor.create_job", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.get_status", new=AsyncMock(return_value=None)),
        patch("framework.agents.tool_executor.process_tool_job", new=_noop_background),
        patch("framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()),
        patch("framework.services.execution_service.ExecutionService.complete_execution_part", new=AsyncMock()) as complete_part,
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    complete_part.assert_awaited_once()
    kwargs = complete_part.await_args.kwargs
    assert kwargs["part_id"] == "tool_call_1"
    assert kwargs["status"] == "cancelled"
