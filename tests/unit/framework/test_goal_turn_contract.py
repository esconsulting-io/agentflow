from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents.goal_turn_contract import (
    goal_turn_is_declared,
)
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from tests.utils.real_data_factory import RealTestDataFactory

_GOAL_ID = RealTestDataFactory.create_unique_id("goal")
_CONVERSATION_ID = RealTestDataFactory.create_unique_id("conversation")
_OWNER_USER_ID = RealTestDataFactory.create_unique_id("owner")
_ARTIFACT_ID = RealTestDataFactory.create_unique_id("artifact")


def _snapshot(
    status: str = "in_progress",
    *,
    extra_metadata: dict[str, object] | None = None,
) -> GoalSnapshot:
    now = datetime(2030, 7, 28, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id=_GOAL_ID,
            conversation_id=_CONVERSATION_ID,
            objective="Prepare the launch",
            status=status,
            version=3,
            created_by_user_id=_OWNER_USER_ID,
            extra_metadata=extra_metadata or {},
            created_at=now,
            updated_at=now,
        )
    )


@pytest.mark.parametrize("status", ["paused", "completed", "cancelled", "blocked"])
async def test_non_runnable_goal_states_are_declared(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    from agentflow_core.agents import goal_turn_contract

    monkeypatch.setattr(goal_turn_contract.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status)))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is True
    assert result.reason == f"goal_status:{status}"


@pytest.mark.parametrize(
    ("has_continuation", "marker", "metadata", "reason"),
    [
        (True, None, {}, "active_continuation"),
        (False, SimpleNamespace(state="active"), {}, "attention_marker"),
        (
            False,
            None,
            {
                "waiting_on_artifact": {
                    "artifact_id": _ARTIFACT_ID,
                    "artifact_type": "email_draft",
                    "summary": "Review the draft",
                    "goal_version": 2,
                }
            },
            "artifact_wait",
        ),
    ],
)
async def test_active_goal_declarations_are_read_from_durable_state(
    monkeypatch: pytest.MonkeyPatch,
    has_continuation: bool,
    marker: SimpleNamespace | None,
    metadata: dict[str, object],
    reason: str,
) -> None:
    from agentflow_core.agents import goal_turn_contract

    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "get_goal",
        AsyncMock(
            return_value=_snapshot(
                status="waiting" if reason == "artifact_wait" else "in_progress",
                extra_metadata=metadata,
            )
        ),
    )
    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "has_active_continuation",
        AsyncMock(return_value=has_continuation),
    )
    monkeypatch.setattr(goal_turn_contract.ConversationService, "get_marker", AsyncMock(return_value=marker))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is True
    assert result.reason == reason


@pytest.mark.parametrize("status", ["in_progress", "waiting"])
async def test_goal_without_future_owner_is_undeclared(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    from agentflow_core.agents import goal_turn_contract

    monkeypatch.setattr(goal_turn_contract.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status)))
    monkeypatch.setattr(goal_turn_contract.GoalService, "has_active_continuation", AsyncMock(return_value=False))
    monkeypatch.setattr(goal_turn_contract.ConversationService, "get_marker", AsyncMock(return_value=None))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is False
    assert result.reason == "undeclared"
