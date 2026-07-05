from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from framework.agents.agent import Agent
from framework.batch.processor import _trigger_agent_background_follow_up
from framework.services.root_agent_follow_up_service import AgentFollowUpResult
from framework.tools.tool import Tool


@pytest.mark.asyncio
async def test_background_follow_up_uses_shared_runner_with_idempotent_seed():
    follow_up_result = AgentFollowUpResult(seed_part_id="msg_bg_job_123", skipped=False)
    with patch(
        "framework.batch.processor.trigger_agent_follow_up",
        new=AsyncMock(return_value=follow_up_result),
    ) as follow_up_mock:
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

    follow_up_mock.assert_awaited_once()
    kwargs = follow_up_mock.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_123"
    assert kwargs["seed_part_id"] == "msg_bg_job_123"
    assert kwargs["trigger_type"] == "background_tool"
    assert kwargs["trigger_display"] == "Background tool completed"
    assert kwargs["call_id_prefix"] == "agent_bg_follow_up"
    assert kwargs["root_call_id"] == "agent_bg_follow_up_job_123"
    assert kwargs["run_on_duplicate_seed"] is False
    assert kwargs["run_on_incomplete_duplicate_seed"] is True
    assert kwargs["run_kwargs"] == {
        "enable_reflection": False,
    }
    assert "- status: completed" in kwargs["prompt"]
    assert "continue it now" in kwargs["prompt"]


@pytest.mark.asyncio
async def test_background_completion_follow_up_keeps_parent_tool_catalog_enabled():
    probe_agent = Agent(
        name="MainAgent",
        description="Probe agent",
        enable_reflection=False,
    )
    probe_agent._register_agent_specific_tools = Mock()
    probe_agent.tool_manager.register_tool(
        Tool(
            name="create_report_artifact",
            description="Create a report artifact",
            func=lambda: {"ok": True},
        )
    )
    captured: dict[str, object] = {}

    async def _trigger_agent_follow_up(**kwargs):
        run_kwargs = kwargs["run_kwargs"]
        selected_tools = run_kwargs.get("selected_tools")
        tool_definitions = probe_agent._resolve_selected_tool_definitions(selected_tools)
        captured["run_kwargs"] = run_kwargs
        captured["tool_names"] = probe_agent._tool_names_from_definitions(tool_definitions)
        return AgentFollowUpResult(seed_part_id="msg_bg_job_123", skipped=False)

    with patch("framework.batch.processor.trigger_agent_follow_up", new=_trigger_agent_follow_up):
        await _trigger_agent_background_follow_up(
            job_id="job_123",
            conversation_id="conv_123",
            role="sub-agent",
            tool_name="ResearchAgent",
            tool_call_id="call_123",
            success=True,
            result={"summary": "research complete"},
            trigger_type="background_sub_agent",
            trigger_display="Background sub-agent completed",
        )

    assert "selected_tools" not in captured["run_kwargs"]
    assert captured["tool_names"] == {"create_report_artifact"}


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
