from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest

from framework.context.tool_context import current_auth_principal
from framework.goals.models import GoalRunData, GoalSnapshot
import framework.services.goal_continuation_jobs as continuation_jobs
from framework.services.goal_service import GoalContinuationRequestRecord
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


def _record() -> GoalContinuationRequestRecord:
    now = datetime(2026, 6, 18, 12, 0, 0)
    return GoalContinuationRequestRecord(
        snapshot=GoalSnapshot(
            goal=GoalRunData(
                id="goal_1",
                conversation_id="conv_1",
                objective="Wait for the world",
                status="waiting",
                version=2,
                created_by_user_id="user_1",
                created_at=now,
                updated_at=now,
            )
        ),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
        continuation_status="active",
    )


async def test_enqueue_goal_continuation_follow_up_logs_job_correlation(monkeypatch: pytest.MonkeyPatch) -> None:
    create_job = AsyncMock(return_value=None)
    logger = Mock()

    monkeypatch.setattr(continuation_jobs, "create_job", create_job)
    monkeypatch.setattr(continuation_jobs, "get_current_tenant", lambda: "tenant_a")
    monkeypatch.setattr(continuation_jobs, "logger", logger)

    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="user_1", tenant_name="tenant_a")
    )
    try:
        job_id = await continuation_jobs.enqueue_goal_continuation_follow_up(_record(), user_id="user_1")
    finally:
        current_auth_principal.reset(principal_token)

    assert job_id.startswith("goal_continuation_")
    create_job.assert_awaited_once()
    logger.info.assert_called_once_with(
        "Goal continuation follow-up job enqueued",
        event="goal_continuation_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": "conv_1",
            "continuation_id": "gcont_1",
            "goal_id": "goal_1",
            "idempotency_key": "reply_1",
            "tenant_id": "tenant_a",
            "user_id": "user_1",
        },
    )
