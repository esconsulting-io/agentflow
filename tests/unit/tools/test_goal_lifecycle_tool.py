from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.budget import tenant_budget_context
from agentflow_core.bundled.tools.goals import lifecycle
from agentflow_core.bundled.tools.goals.lifecycle import start_goal
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.goals import feature_policy
from agentflow_core.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY
from agentflow_core.goals.knowledge_base_context import GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.tools.runtime_context import build_tool_runtime_context


@pytest.fixture(autouse=True)
def _goals_enabled_for_contoso(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"contoso"}))


def _now() -> datetime:
    return datetime(2026, 7, 1, 12, 0, 0)


def _snapshot(**overrides: Any) -> GoalSnapshot:
    goal = GoalRunData(
        id="goal_1",
        conversation_id="conv_1",
        objective="Prepare the launch update",
        status="in_progress",
        version=1,
        created_by_user_id="auth0|user_1",
        created_at=_now(),
        updated_at=_now(),
    )
    return GoalSnapshot(goal=goal.model_copy(update=overrides))


def _kb_scope() -> KnowledgeBaseScopeProjection:
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="contoso", scope_type="account", scope_id="account-a"),)
        )
    )


async def test_start_goal_tool_uses_current_turn_as_first_response(monkeypatch: pytest.MonkeyPatch) -> None:
    create_goal = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "contoso")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    result = await start_goal(
        objective="Prepare the launch update",
        criteria=["Draft a summary"],
        runtime=build_tool_runtime_context(
            call_id="call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            request_context=RuntimeContext(
                memory_enabled=True,
                budget_context=tenant_budget_context("contoso"),
                knowledge_base_scope=_kb_scope(),
            ),
        ),
    )

    create_goal.assert_awaited_once()
    payload = create_goal.await_args.args[0]
    assert payload.conversation_id == "conv_1"
    assert payload.created_by_user_id == "auth0|user_1"
    assert payload.actor_type == "agent"
    assert payload.actor_id == "call_1"
    assert payload.metadata["autonomy"] == "supervised"
    assert payload.metadata["created_by"] == "agent_tool"
    assert payload.metadata["tool_call_id"] == "call_1"
    assert payload.metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY]["funderSubject"]["subjectId"] == "contoso"
    assert payload.metadata[GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY] == _kb_scope().to_payload()
    assert set(payload.metadata) == {
        "autonomy",
        "created_by",
        "tool_call_id",
        GOAL_BUDGET_CONTEXT_METADATA_KEY,
        GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    }
    assert result == {
        "result": "created",
        "follow_up_status": "current_turn",
        "goal_id": "goal_1",
        "conversation_id": "conv_1",
        "status": "in_progress",
        "version": 1,
        "objective": "Prepare the launch update",
        "criteria_count": 0,
    }


async def test_start_goal_tool_records_operating_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    create_goal = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "contoso")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    await start_goal(
        objective="Coordinate the renewal follow-up",
        criteria=["Send a reviewed customer reply"],
        operating_boundaries="Draft customer-facing messages for review before sending.",
        runtime=build_tool_runtime_context(
            call_id="call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
            request_context=RuntimeContext(memory_enabled=True, budget_context=tenant_budget_context("contoso")),
        ),
    )

    payload = create_goal.await_args.args[0]
    assert payload.metadata["operating_boundaries"] == "Draft customer-facing messages for review before sending."
    assert payload.metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY]["funderSubject"]["subjectId"] == "contoso"


async def test_start_goal_tool_fails_closed_without_budget_context(monkeypatch: pytest.MonkeyPatch) -> None:
    create_goal = AsyncMock()
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "contoso")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    with pytest.raises(ToolError, match="requires the trusted budget context"):
        await start_goal(
            objective="Prepare the launch update",
            runtime=build_tool_runtime_context(
                call_id="call_1",
                conversation_id="conv_1",
                user_id="auth0|user_1",
            ),
        )

    create_goal.assert_not_awaited()


async def test_start_goal_tool_rejects_noncanonical_operating_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_goal = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "contoso")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    with pytest.raises(ToolError, match="operating_boundaries must be a non-empty exact string"):
        await start_goal(
            objective="Coordinate the renewal follow-up",
            operating_boundaries=" Draft customer-facing messages for review.",
            runtime=build_tool_runtime_context(
                call_id="call_1",
                conversation_id="conv_1",
                user_id="auth0|user_1",
                request_context=RuntimeContext(memory_enabled=True, budget_context=tenant_budget_context("contoso")),
            ),
        )

    create_goal.assert_not_awaited()
