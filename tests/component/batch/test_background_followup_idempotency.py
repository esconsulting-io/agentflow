from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import _trigger_agent_background_followup
from framework.services.agent_follow_up_service import AgentFollowUpResult


@pytest.mark.asyncio
async def test_background_followup_uses_shared_runner_with_idempotent_seed():
    follow_up_result = AgentFollowUpResult(seed_part_id="msg_bg_job_123", skipped=False)
    with patch(
        "framework.batch.processor.trigger_agent_follow_up",
        new=AsyncMock(return_value=follow_up_result),
    ) as follow_up_mock:
        await _trigger_agent_background_followup(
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

    follow_up_mock.assert_awaited_once()
    kwargs = follow_up_mock.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_123"
    assert kwargs["seed_part_id"] == "msg_bg_job_123"
    assert kwargs["trigger_type"] == "background_tool"
    assert kwargs["trigger_display"] == "Background tool completed"
    assert kwargs["call_id_prefix"] == "agent_bg_followup"
    assert kwargs["run_on_duplicate_seed"] is True
    assert kwargs["run_kwargs"] == {
        "selected_tools": [],
        "enable_planning": False,
        "enable_reflection": False,
    }
    assert "- status: completed" in kwargs["prompt"]


@pytest.mark.asyncio
async def test_background_followup_propagates_shared_runner_errors():
    with (
        patch(
            "framework.batch.processor.trigger_agent_follow_up",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        pytest.raises(RuntimeError, match="database unavailable"),
    ):
        await _trigger_agent_background_followup(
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
