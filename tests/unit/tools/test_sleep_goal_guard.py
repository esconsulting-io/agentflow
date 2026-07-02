from datetime import datetime, timedelta, timezone
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.exceptions import ToolError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

sleep_module = importlib.import_module("tools.scheduling.sleep")


async def test_sleep_schedules_simple_non_goal_pause():
    create_wakeup = AsyncMock()
    get_active_goal = AsyncMock(return_value=None)

    with (
        patch.object(sleep_module.GoalService, "get_active_goal", new=get_active_goal),
        patch.object(sleep_module, "create_scheduled_wakeup", new=create_wakeup),
    ):
        started_at = datetime.now(timezone.utc)
        result = await sleep_module.sleep(
            60,
            note="Check the import again.",
            conversation_id="conv_1",
            call_id="call_1",
        )
        finished_at = datetime.now(timezone.utc)

    assert result["status"] == "scheduled"
    assert result["seconds"] == 60
    assert result["note"] == "Check the import again."
    get_active_goal.assert_awaited_once_with("conv_1")
    create_wakeup.assert_awaited_once()
    wakeup_kwargs = create_wakeup.await_args.kwargs
    assert wakeup_kwargs["wakeup_id"] == result["wakeup_id"]
    assert wakeup_kwargs["conversation_id"] == "conv_1"
    assert wakeup_kwargs["tool_call_id"] == "call_1"
    assert wakeup_kwargs["note"] == "Check the import again."
    assert wakeup_kwargs["scheduled_seconds"] == 60
    assert wakeup_kwargs["max_attempts"] == 5
    assert started_at + timedelta(seconds=60) <= wakeup_kwargs["run_at"]
    assert wakeup_kwargs["run_at"] <= finished_at + timedelta(seconds=60)


async def test_sleep_rejects_active_goal_pause_before_scheduling():
    create_wakeup = AsyncMock()
    get_active_goal = AsyncMock(return_value=SimpleNamespace(goal=SimpleNamespace(status="in_progress")))

    with (
        patch.object(sleep_module.GoalService, "get_active_goal", new=get_active_goal),
        patch.object(sleep_module, "create_scheduled_wakeup", new=create_wakeup),
        pytest.raises(ToolError, match="Active goals must use delay, wait_until, or wait_for_any") as exc_info,
    ):
        await sleep_module.sleep(
            60,
            note="Follow up later.",
            conversation_id="conv_1",
            call_id="call_1",
        )

    assert exc_info.value.tool_name == "sleep"
    assert exc_info.value.is_retryable is False
    assert exc_info.value.error_type == "VALIDATION_ERROR"
    get_active_goal.assert_awaited_once_with("conv_1")
    create_wakeup.assert_not_awaited()


async def test_sleep_fails_closed_when_goal_state_cannot_be_verified():
    create_wakeup = AsyncMock()
    get_active_goal = AsyncMock(side_effect=RuntimeError("database unavailable"))

    with (
        patch.object(sleep_module.GoalService, "get_active_goal", new=get_active_goal),
        patch.object(sleep_module, "create_scheduled_wakeup", new=create_wakeup),
        pytest.raises(ToolError, match="could not verify whether this conversation has an active goal") as exc_info,
    ):
        await sleep_module.sleep(
            60,
            note="Follow up later.",
            conversation_id="conv_1",
            call_id="call_1",
        )

    assert exc_info.value.tool_name == "sleep"
    assert exc_info.value.is_retryable is False
    assert exc_info.value.error_type == "VALIDATION_ERROR"
    get_active_goal.assert_awaited_once_with("conv_1")
    create_wakeup.assert_not_awaited()
