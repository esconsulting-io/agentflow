"""A parent's Stop fences its background sub-agent, reaches its live or future worker, and stops its subtree.

Real PostgreSQL, Redis, batch jobs and cancellation registry; only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.batch import job_cancellation, job_store
from agentflow_core.bundled.tools.internal import background_sub_agents
from agentflow_core.cancellation import _cancel_key, cancelled_outcome, deregister_call
from agentflow_core.context.call_registration import register_call
from agentflow_core.database.connection import get_async_session
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import TERMINAL_OUTCOME_USER_STOPPED, build_execution_part_id
from agentflow_core.job_admission import JobMetadata
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.redis_pool import get_shared_redis
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import CompletionIntent
from tests.integration.test_root_background_cancellation import ROOT, background_child, live_call, statuses

pytestmark = [pytest.mark.integration, pytest.mark.database]


def parent_control_runtime(state: CompletionIntent) -> ToolRuntimeContext:
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    return build_tool_runtime_context(
        call_id=f"control_{uuid.uuid4().hex}",
        parent_call_id=ROOT,
        root_call_id=ROOT,
        conversation_id=state.cid,
        agent_id=state.agent_id,
        tenant_id=state.tenant,
        user_id=state.owner,
        request_context=RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT),
    )


async def stop(state: CompletionIntent, job_id: str) -> dict:
    runtime = parent_control_runtime(state)
    with bound_scope_partition(state.partition):
        return await background_sub_agents.stop_agent(job_id, runtime=runtime)


async def subtree_jobs(state: CompletionIntent, parent_call_id: str) -> list[str]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text(
                "SELECT status FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation' "
                "AND metadata->'config'->>'conversation_id'=:cid AND metadata->'config'->>'parent_call_id'=:parent"
            ),
            {"cid": state.cid, "parent": parent_call_id},
        )
    return list(rows.scalars())


async def test_parent_stops_queued_manager_with_its_request_and_running_descendants(completion_intent):
    """Fails if a queued manager's request stays open or its already-running child keeps working."""
    state = completion_intent
    manager_call, manager_job = await background_child(state, status="queued")
    leaf_call, leaf_job = await background_child(state, parent_call_id=manager_call, depth=2)
    leaf_worker = await live_call(state, leaf_job)

    result = await stop(state, manager_job)
    await drain_background_tasks(timeout=15)

    assert (result["stopped"], result["status"]) == (True, "cancelled")
    assert await asyncio.wait_for(leaf_worker, 5) == TERMINAL_OUTCOME_USER_STOPPED
    assert await statuses(manager_job, leaf_job) == {manager_job: "cancelled", leaf_job: "cancelled"}
    assert await subtree_jobs(state, manager_call) == ["completed"]
    async with get_async_session() as session:
        request = (
            await session.execute(
                sa.text("SELECT status FROM conversation_parts WHERE id=:id"),
                {"id": build_execution_part_id(state.cid, manager_call)},
            )
        ).scalar_one()
    assert request == "cancelled"


async def test_stop_before_the_claimed_worker_registers_is_consumed_at_registration(completion_intent):
    """Fails if a Stop that lands between claim and registration is lost and the worker runs anyway."""
    state = completion_intent
    manager_call, manager_job = await background_child(state)  # claimed, worker not yet registered
    redis = await get_shared_redis()
    try:
        result = await stop(state, manager_job)

        # #1705's contract: an unregistered worker's stop is a queued marker plus the fenced row.
        assert (result["stopped"], result["status"]) == (True, "cancellation_requested")
        assert await redis.get(_cancel_key(manager_job)) is not None
        token = await register_call(manager_job, tenant=state.tenant, user_id=state.owner, require_distributed=True)
        try:
            assert token.is_set()
            assert cancelled_outcome(token) == TERMINAL_OUTCOME_USER_STOPPED
        finally:
            await deregister_call(manager_job)
        assert await statuses(manager_job) == {manager_job: "cancelled"}
    finally:
        await redis.delete(_cancel_key(manager_job))
        await drain_background_tasks(timeout=15)


async def test_nonchat_background_cancellation_queues_no_subtree_stop(completion_intent):
    """Fails if a job without a conversation queues conversation cleanup it cannot own."""
    state = completion_intent
    job_id = f"sub_agent_nonchat_{uuid.uuid4().hex}"
    await job_store.create_job(
        job_id,
        state.owner,
        [],
        JobMetadata(
            operation="sub_agent_async",
            config={"conversation_id": None, "tool_call_id": job_id, "tool_name": state.child_name},
        ),
    )
    try:
        assert await job_cancellation.mark_cancelled(job_id) is True
        async with get_async_session() as session:
            queued = await session.scalar(
                sa.text(
                    "SELECT count(*) FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation' "
                    "AND metadata->'config'->>'parent_call_id'=:parent"
                ),
                {"parent": job_id},
            )
        assert queued == 0
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
            await session.commit()
