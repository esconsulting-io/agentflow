from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import _trigger_agent_background_follow_up
from framework.services.root_agent_follow_up_service import AgentFollowUpResult


@pytest.mark.asyncio
async def test_background_follow_up_propagates_shared_runner_errors():
    with (
        patch(
            "framework.batch.processor.trigger_agent_follow_up",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        pytest.raises(RuntimeError, match="database unavailable"),
    ):
        await _trigger_agent_background_follow_up(
            job_id="job_123",
            conversation_id="conv_123",
            role="tool",
            tool_name="tool_x",
            tool_call_id="call_123",
            success=True,
            result={"ok": True},
            trigger_type="background_tool",
            trigger_display="Background tool completed",
        )


@pytest.mark.asyncio
async def test_background_follow_up_raises_when_shared_runner_reports_failure():
    follow_up_result = AgentFollowUpResult(
        seed_part_id="msg_bg_job_123",
        skipped=False,
        error={"error_message": "transient database failure"},
    )
    with (
        patch(
            "framework.batch.processor.trigger_agent_follow_up",
            new=AsyncMock(return_value=follow_up_result),
        ),
        pytest.raises(RuntimeError, match="transient database failure"),
    ):
        await _trigger_agent_background_follow_up(
            job_id="job_123",
            conversation_id="conv_123",
            role="tool",
            tool_name="tool_x",
            tool_call_id="call_123",
            success=True,
            result={"ok": True},
            trigger_type="background_tool",
            trigger_display="Background tool completed",
        )
