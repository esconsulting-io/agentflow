from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.background_follow_up import (
    build_background_completion_follow_up_payload,
    knowledge_base_scope_from_async_job_config,
)
from framework.batch.processor import _trigger_agent_background_follow_up
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.root_agent_follow_up_service import AgentFollowUpResult


def _kb_scope() -> KnowledgeBaseScopeProjection:
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )


@pytest.mark.asyncio
async def test_background_follow_up_restores_job_kb_scope_without_an_active_goal():
    follow_up_result = AgentFollowUpResult(seed_part_id="msg_bg_job_123", skipped=False)
    request_context = RuntimeContext(knowledge_base_scope=_kb_scope())
    with (
        patch(
            "framework.services.goal_follow_up_context.load_goal_follow_up_context",
            new=AsyncMock(return_value=None),
        ) as load_goal_context,
        patch(
            "framework.batch.processor.trigger_agent_follow_up",
            new=AsyncMock(return_value=follow_up_result),
        ) as follow_up_mock,
    ):
        await _trigger_agent_background_follow_up(
            job_id="job_123",
            conversation_id="conv_123",
            role="tool",
            tool_name="tool_x",
            tool_call_id="call_123",
            success=True,
            result={"ok": True},
            request_context=request_context,
        )
        run_kwargs = await follow_up_mock.await_args.kwargs["prepare_run_kwargs"]()

    load_goal_context.assert_awaited_once_with(conversation_id="conv_123", request_context=request_context)
    assert run_kwargs["request_context"].knowledge_base_scope == _kb_scope()


def test_background_completion_payload_and_stale_recovery_preserve_kb_scope():
    payload = build_background_completion_follow_up_payload(
        job_id="job_123",
        conversation_id="conv_123",
        role="tool",
        tool_name="tool_x",
        tool_call_id="call_123",
        success=True,
        result={"ok": True},
        knowledge_base_scope=_kb_scope(),
    )

    assert payload["knowledge_base_scope"] == _kb_scope().to_payload()
    assert (
        knowledge_base_scope_from_async_job_config(
            {"request_context": {"knowledge_base_scope": _kb_scope().to_payload()}}
        )
        == _kb_scope()
    )
    assert (
        knowledge_base_scope_from_async_job_config({"tool_runtime": {"knowledge_base_scope": _kb_scope().to_payload()}})
        == _kb_scope()
    )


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
