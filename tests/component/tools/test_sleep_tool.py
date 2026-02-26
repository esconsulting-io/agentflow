from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.exceptions import ToolError
from tools.scheduling.sleep import sleep


@pytest.mark.asyncio
async def test_sleep_schedules_wakeup_and_returns_normalized_note():
    with (
        patch("tools.scheduling.sleep.build_call_id", return_value="sleep_task_123"),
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

    assert result == {
        "status": "scheduled",
        "seconds": 90,
        "note": "follow up with customer",
        "task_id": "sleep_task_123",
    }

    call_kwargs = create_scheduled_wakeup_mock.await_args.kwargs
    assert call_kwargs["wakeup_id"] == "sleep_task_123"
    assert call_kwargs["conversation_id"] == "conv_123"
    assert call_kwargs["tool_call_id"] == "call_123"
    assert call_kwargs["note"] == "follow up with customer"
    assert call_kwargs["scheduled_seconds"] == 90
    assert call_kwargs["max_attempts"] == 5
    assert call_kwargs["run_at"].tzinfo is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, 86_401])
async def test_sleep_rejects_seconds_out_of_range(seconds: int):
    with pytest.raises(ToolError, match="seconds must be between 1 and 86400"):
        await sleep(
            seconds=seconds,
            note="anything",
            conversation_id="conv_123",
            call_id="call_123",
        )


@pytest.mark.asyncio
async def test_sleep_requires_conversation_id():
    with pytest.raises(ToolError, match="sleep requires conversation_id"):
        await sleep(
            seconds=30,
            note="note",
            conversation_id="",
            call_id="call_123",
        )


@pytest.mark.asyncio
async def test_sleep_requires_call_id():
    with pytest.raises(ToolError, match="sleep requires call_id"):
        await sleep(
            seconds=30,
            note="note",
            conversation_id="conv_123",
            call_id="",
        )
