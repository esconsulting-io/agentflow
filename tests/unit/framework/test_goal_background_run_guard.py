from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from framework.database.base import ConversationRunData
from framework.services.goal_background_run_guard import (
    GoalBackgroundRunInFlightError,
    ensure_goal_background_run_slot,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _run(run_id: str, root_call_id: str) -> ConversationRunData:
    now = datetime(2026, 7, 4, 12, 0, 0)
    return ConversationRunData(
        id=run_id,
        conversation_id="conv_1",
        root_call_id=root_call_id,
        started_at=now,
        updated_at=now,
    )


async def test_goal_background_run_guard_checks_all_active_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_background_run_guard

    list_runs = AsyncMock(return_value=[_run("run_same_root", "root_1"), _run("run_other_root", "root_2")])
    monkeypatch.setattr(goal_background_run_guard.ConversationService, "list_runs", list_runs)

    with pytest.raises(GoalBackgroundRunInFlightError) as error:
        await ensure_goal_background_run_slot(conversation_id="conv_1", root_call_id="root_1")

    assert error.value.active_run_id == "run_other_root"
    list_runs.assert_awaited_once()


async def test_goal_background_run_guard_allows_same_root_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_background_run_guard

    list_runs = AsyncMock(return_value=[_run("run_1", "root_1"), _run("run_2", "root_1")])
    monkeypatch.setattr(goal_background_run_guard.ConversationService, "list_runs", list_runs)

    await ensure_goal_background_run_slot(conversation_id="conv_1", root_call_id="root_1")

    list_runs.assert_awaited_once()
