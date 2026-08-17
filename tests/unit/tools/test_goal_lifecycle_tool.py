from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.tools.runtime_context import build_tool_runtime_context
from tools.goals import lifecycle
from tools.goals.lifecycle import start_goal

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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


async def test_start_goal_tool_uses_current_turn_as_first_response(monkeypatch: pytest.MonkeyPatch) -> None:
    create_goal = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "syncly")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    result = await start_goal(
        objective="Prepare the launch update",
        criteria=["Draft a summary"],
        runtime=build_tool_runtime_context(
            call_id="call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
        ),
    )

    create_goal.assert_awaited_once()
    payload = create_goal.await_args.args[0]
    assert payload.conversation_id == "conv_1"
    assert payload.created_by_user_id == "auth0|user_1"
    assert payload.actor_type == "agent"
    assert payload.actor_id == "call_1"
    assert payload.metadata == {
        "autonomy": "supervised",
        "created_by": "agent_tool",
        "tool_call_id": "call_1",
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
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "syncly")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    await start_goal(
        objective="Coordinate the renewal follow-up",
        criteria=["Send a reviewed customer reply"],
        operating_boundaries="Draft customer-facing messages for review before sending.",
        runtime=build_tool_runtime_context(
            call_id="call_1",
            conversation_id="conv_1",
            user_id="auth0|user_1",
        ),
    )

    payload = create_goal.await_args.args[0]
    assert payload.metadata == {
        "autonomy": "supervised",
        "created_by": "agent_tool",
        "tool_call_id": "call_1",
        "operating_boundaries": "Draft customer-facing messages for review before sending.",
    }


async def test_start_goal_tool_rejects_noncanonical_operating_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_goal = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "syncly")
    monkeypatch.setattr(lifecycle.GoalService, "create_goal", create_goal)

    with pytest.raises(ToolError, match="operating_boundaries must be a non-empty exact string"):
        await start_goal(
            objective="Coordinate the renewal follow-up",
            operating_boundaries=" Draft customer-facing messages for review.",
            runtime=build_tool_runtime_context(
                call_id="call_1",
                conversation_id="conv_1",
                user_id="auth0|user_1",
            ),
        )

    create_goal.assert_not_awaited()
