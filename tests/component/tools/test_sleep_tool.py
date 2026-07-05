from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.exceptions import ToolError
from framework.registry import tool_registry
from tools.scheduling.sleep import sleep


def test_sleep_is_main_agent_only_and_approval_gated():
    tool = sleep.get()

    main_agent_tool_names = {
        registered_tool.name for registered_tool in tool_registry.get_code_tools_for_agent(MAIN_AGENT_NAME)
    }
    records_agent_tool_names = {
        registered_tool.name for registered_tool in tool_registry.get_code_tools_for_agent("RecordsAgent")
    }
    assert tool.name in main_agent_tool_names
    assert tool.name not in records_agent_tool_names
    assert tool.approval_config is not None
    assert tool.approval_config.enabled is True


@pytest.mark.asyncio
async def test_sleep_schedules_wakeup_and_preserves_note():
    with (
        patch("tools.scheduling.sleep.build_call_id", return_value="sleep_task_123"),
        patch("tools.scheduling.sleep.GoalService.get_active_goal", new=AsyncMock(return_value=None)),
        patch(
            "tools.scheduling.sleep.create_scheduled_wakeup",
            new=AsyncMock(),
        ) as create_scheduled_wakeup_mock,
    ):
        result = await sleep(
            seconds=90,
            note="  follow   up   with customer  ",
            conversation_id="conv_123",
            call_id="call_123",
        )

    scheduled_for = datetime.fromisoformat(result["scheduled_for"])
    assert result == {
        "status": "scheduled",
        "seconds": 90,
        "scheduled_for": result["scheduled_for"],
        "note": "  follow   up   with customer  ",
        "wakeup_id": "sleep_task_123",
    }

    call_kwargs = create_scheduled_wakeup_mock.await_args.kwargs
    assert call_kwargs["wakeup_id"] == "sleep_task_123"
    assert call_kwargs["conversation_id"] == "conv_123"
    assert call_kwargs["tool_call_id"] == "call_123"
    assert call_kwargs["note"] == "  follow   up   with customer  "
    assert call_kwargs["scheduled_seconds"] == 90
    assert call_kwargs["max_attempts"] == 5
    assert call_kwargs["run_at"].tzinfo is not None
    assert call_kwargs["run_at"] == scheduled_for
    assert timedelta(seconds=80) <= scheduled_for - datetime.now(timezone.utc) <= timedelta(seconds=95)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, 86_401, True, 1.5, "30"])
async def test_sleep_rejects_invalid_seconds(seconds: object):
    with pytest.raises(ToolError, match="seconds must be"):
        await sleep(
            seconds=seconds,
            note="anything",
            conversation_id="conv_123",
            call_id="call_123",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_id", ["", " conv_123 ", "conv 123", None])
async def test_sleep_rejects_invalid_conversation_id(conversation_id: object):
    with pytest.raises(ToolError, match="sleep requires conversation_id"):
        await sleep(
            seconds=30,
            note="note",
            conversation_id=conversation_id,
            call_id="call_123",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("call_id", ["", " call_123 ", "call 123", None])
async def test_sleep_rejects_invalid_call_id(call_id: object):
    with pytest.raises(ToolError, match="sleep requires call_id"):
        await sleep(
            seconds=30,
            note="note",
            conversation_id="conv_123",
            call_id=call_id,
        )


@pytest.mark.asyncio
async def test_sleep_rejects_non_string_note():
    with pytest.raises(ToolError, match="note must be a string"):
        await sleep(
            seconds=30,
            note=None,
            conversation_id="conv_123",
            call_id="call_123",
        )


@pytest.mark.asyncio
async def test_sleep_rejects_oversized_note():
    with pytest.raises(ToolError, match="note cannot exceed 2000 characters"):
        await sleep(
            seconds=30,
            note="x" * 2001,
            conversation_id="conv_123",
            call_id="call_123",
        )
