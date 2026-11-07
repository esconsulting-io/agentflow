from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from framework.batch import job_store
from framework.goals.models import GoalContinuationData
from framework.services import goal_timer_jobs, goal_workflow_cancellation
from framework.services.goal_service import GoalService
from framework.services.goal_timer_jobs import goal_timer_job_id
from tests.fixtures.principals import set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _continuation() -> GoalContinuationData:
    now = datetime(2026, 7, 30, 12, 0, 0)
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=3,
        status="completed",
        summary="Wait for a reply or either check-in",
        workflow_id="journey_1",
        workflow_run_id="run_1",
        extra_metadata={
            "waitSignature": {
                "config": {
                    "branches": [
                        {
                            "id": "reply",
                            "waitType": "event",
                            "source": "mail",
                            "eventType": "email_received",
                        },
                        {
                            "id": "first_check",
                            "waitType": "timer",
                            "durationValue": 30,
                            "durationUnit": "minutes",
                        },
                        {
                            "id": "second_check",
                            "waitType": "date",
                            "targetDate": "2026-07-31T12:00:00Z",
                        },
                    ]
                }
            }
        },
        created_at=now,
        updated_at=now,
    )


async def test_closed_wait_cancels_timer_losers_but_not_running_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    winner_job_id = goal_timer_job_id(continuation.id, "first_check")
    cancel_job = AsyncMock(return_value=True)
    cancel_workflow = AsyncMock()
    monkeypatch.setattr(job_store, "mark_cancelled", cancel_job)
    monkeypatch.setattr(
        goal_workflow_cancellation,
        "cancel_goal_external_wait_best_effort",
        cancel_workflow,
    )

    await GoalService._cancel_transports_for_closed_continuations(
        [continuation],
        reason="Wait completed",
        winning_timer_job_id=winner_job_id,
    )

    cancel_job.assert_awaited_once_with(
        goal_timer_job_id(continuation.id, "second_check"),
        "Wait completed",
    )
    cancel_workflow.assert_awaited_once_with(workflow_run_id="run_1", reason="Wait completed")


async def test_enqueue_goal_timer_persists_branch_identity_and_wake_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_job = AsyncMock()
    monkeypatch.setattr(goal_timer_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_timer_jobs, "get_current_tenant", lambda: "tenant_1")
    set_full_context_fixture(None, "tenant_1", "auth0|owner")
    run_after = datetime(2026, 7, 30, 14, 0, 0)
    payload = {"branch_id": "check_in", "purpose": "Reassess"}

    job_id = await goal_timer_jobs.enqueue_goal_timer(
        goal_id="goal_1",
        conversation_id="conv_1",
        continuation_id="gcont_1",
        branch_id="check_in",
        reason="timer_fired",
        payload=payload,
        user_id="auth0|owner",
        run_after=run_after,
    )

    assert job_id == goal_timer_job_id("gcont_1", "check_in")
    _, user_id, items, metadata = create_job.await_args.args
    assert user_id == "auth0|owner"
    assert items == []
    assert metadata.operation == "goal_timer"
    assert metadata.idempotency_key == "goal_timer:gcont_1:check_in"
    assert metadata.config == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "goal_id": "goal_1",
        "continuation_id": "gcont_1",
        "branch_id": "check_in",
        "wake_reason": "timer_fired",
        "wake_payload": payload,
    }
    assert create_job.await_args.kwargs["run_after"].isoformat() == "2026-07-30T14:00:00+00:00"
