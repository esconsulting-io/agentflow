from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents import goal_check_now_jobs
from agentflow_core.agents.goal_check_now_jobs import (
    GOAL_CHECK_NOW_OPERATION,
    GoalCheckNowAlreadyQueuedError,
    enqueue_goal_check_now,
)
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationData
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

GOAL_ID = RealTestDataFactory.create_unique_id("goal")
CONVERSATION_ID = RealTestDataFactory.create_unique_id("conversation")
TENANT_ID = RealTestDataFactory.create_unique_id("tenant")
GOAL_OWNER_ID = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('goal-owner')}")


def _snapshot() -> GoalSnapshot:
    now = datetime(2026, 7, 27, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id=GOAL_ID,
            conversation_id=CONVERSATION_ID,
            objective="Book the meeting",
            status="waiting",
            version=3,
            created_by_user_id=GOAL_OWNER_ID,
            created_at=now,
            updated_at=now,
        )
    )


async def test_enqueue_goal_check_now_persists_minimal_reassessment_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    create_job = AsyncMock(return_value=None)
    guard = AsyncMock(return_value=None)
    monkeypatch.setattr(goal_check_now_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_check_now_jobs, "ensure_goal_background_run_slot", guard)
    monkeypatch.setattr(goal_check_now_jobs, "get_current_tenant", lambda: TENANT_ID)

    budget_context = tenant_budget_context(TENANT_ID)
    job_id = await enqueue_goal_check_now(
        snapshot=_snapshot(),
        user_id=GOAL_OWNER_ID,
        model_policy_overlay=None,
        budget_context=budget_context,
    )

    assert job_id == f"goal_check_now_{GOAL_ID}_3"
    guard.assert_awaited_once()
    _, _, items, metadata = create_job.await_args.args
    assert items == []
    assert metadata.operation == GOAL_CHECK_NOW_OPERATION
    assert metadata.budget_context == budget_context.model_dump(mode="json", by_alias=True)
    assert metadata.idempotency_key == f"goal_check_now:{GOAL_ID}:3"
    assert metadata.config == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": CONVERSATION_ID,
        "goal_id": GOAL_ID,
        "goal_version": 3,
    }


async def test_enqueue_goal_check_now_rejects_existing_running_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        goal_check_now_jobs,
        "create_job",
        AsyncMock(return_value={"status": "queued"}),
    )
    monkeypatch.setattr(goal_check_now_jobs, "ensure_goal_background_run_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(goal_check_now_jobs, "get_current_tenant", lambda: TENANT_ID)

    with pytest.raises(GoalCheckNowAlreadyQueuedError):
        await enqueue_goal_check_now(
            snapshot=_snapshot(),
            user_id=GOAL_OWNER_ID,
            model_policy_overlay=None,
            budget_context=tenant_budget_context(TENANT_ID),
        )


async def test_batch_worker_routes_goal_check_now_job_to_reassessment_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.workers import agent_jobs as processor

    user_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('goal-editor')}")
    process_job = AsyncMock()
    monkeypatch.setattr(processor, "get_status", AsyncMock(return_value={"status": "queued"}))
    monkeypatch.setattr(
        ConversationService,
        "get_conversation",
        AsyncMock(
            return_value=ConversationData(
                id=CONVERSATION_ID,
                origin_type="user_chat",
                agent_id="MainAgent",
                created_at=datetime(2026, 7, 27, 12, 0, 0),
                updated_at=datetime(2026, 7, 27, 12, 0, 0),
            )
        ),
    )
    monkeypatch.setattr(processor, "process_goal_check_now_job", process_job)
    worker = BatchJobWorker(tenant=TENANT_ID)

    await worker._process_job(  # noqa: SLF001 - verifies the durable worker dispatch boundary.
        {
            "id": f"goal_check_now_{GOAL_ID}_3",
            "claim_generation": 0,
            "created_by_user_id": user_id,
            "metadata": {
                "operation": GOAL_CHECK_NOW_OPERATION,
                "tenant_id": TENANT_ID,
                "model_policy_overlay": None,
                "budget_context": tenant_budget_context(TENANT_ID).model_dump(mode="json", by_alias=True),
                "runtime_scope_snapshot": None,
                "config": {
                    "background_auth_mode": "internal_proxy",
                    "conversation_id": CONVERSATION_ID,
                    "goal_id": GOAL_ID,
                    "goal_version": 3,
                },
            },
        }
    )
    await worker._async_job_tasks[f"goal_check_now_{GOAL_ID}_3"]  # noqa: SLF001

    process_job.assert_awaited_once_with(
        tenant_id=TENANT_ID,
        user_id=user_id,
        job_id=f"goal_check_now_{GOAL_ID}_3",
        goal_id=GOAL_ID,
        expected_goal_version=3,
    )
