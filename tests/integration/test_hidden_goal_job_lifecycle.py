"""Normal worker dispatch must establish shared cancellation before starting a goal's paid turn."""

from __future__ import annotations

import pytest

from agentflow_core.batch.goal_progress_jobs import enqueue_goal_progress_follow_up
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.cancellation import _cancel_key, active_calls, queue_call_cancellation
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from agentflow_core.goals.models import GoalCreate
from agentflow_core.utils.redis_pool import get_shared_redis
from tests.integration.test_background_completion_coalescing import make_runnable
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs
from tests.integration.test_internal_wake_jobs import job_row

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_goal_progress_worker_defers_unknown_cancellation_before_model_and_resumes(funded_agent_runtime):
    state = funded_agent_runtime
    await bootstrap_tenant(await get_database())
    with bound_scope_partition(state.partition):
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=state.cid,
                objective="Summarize the completed work",
                created_by_user_id=state.owner,
                actor_type="user",
                actor_id=state.owner,
                metadata={
                    GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(tenant_budget_context(state.tenant))
                },
            )
        )
        job_id = await enqueue_goal_progress_follow_up(snapshot=snapshot, reason_key="resumed", run_user_id=state.owner)
    call_id = f"batch_{job_id}"
    assert await queue_call_cancellation(
        call_id, tenant=state.tenant, user_id=state.owner, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE
    )
    await run_queued_jobs(state)
    deferred = await job_row(job_id)
    assert deferred.status == "queued"
    assert deferred.failed_attempts == 0
    assert deferred.run_after is not None
    assert state.provider_calls == []
    assert call_id not in active_calls.calls

    redis = await get_shared_redis()
    await redis.delete(_cancel_key(call_id))
    await make_runnable(job_id)
    await run_queued_jobs(state)
    completed = await job_row(job_id)
    assert completed.status == "completed"
    assert completed.failed_attempts == 0
    current = await GoalService.get_goal(snapshot.goal.id)
    assert len(state.provider_calls) == 1, str(current.goal.extra_metadata.get("error"))
    assert current.goal.version > snapshot.goal.version
    assert call_id not in active_calls.calls
