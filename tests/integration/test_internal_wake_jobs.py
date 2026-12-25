"""Review fixes for internal root-wake jobs: deferral, admission-time capacity, lock order and wake budgets.

Real PostgreSQL, Redis, outbox, jobs and root-turn lease; only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa

from agentflow_core.agents.child_message_wake_jobs import child_message_wake_job_id
from agentflow_core.batch import background_follow_up_jobs, job_store
from agentflow_core.batch.internal_wake_jobs import INTERNAL_WAKE_JOB_MAX_ATTEMPTS
from agentflow_core.batch.wake_throttle import (
    conversation_wake_budget,
    interim_wake_concurrency,
    interim_wake_slot,
)
from agentflow_core.cancellation import _cancel_key, queue_call_cancellation
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.job_control import job_claim
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.redis_pool import get_shared_redis
from tests.integration.conftest import CompletionIntent
from tests.integration.test_background_completion_coalescing import make_runnable, queue_follow_up
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs
from tests.integration.test_root_child_question_continuation import ask_parent, running_child, wake_job

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def job_row(job_id: str) -> sa.Row:
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text("SELECT status, run_after, failed_attempts, metadata FROM batch_jobs WHERE id=:id"),
                {"id": job_id},
            )
        ).one()


async def test_unverifiable_cancellation_at_registration_defers_without_spending_attempts(completion_intent):
    """Fix 1: an INCOMPLETE token at registration must defer, never burn retries or skip the parent."""
    state = completion_intent
    job_id = await queue_follow_up(state, state.payload)
    # The queue fixture may already have recovered the first dispatch's dead claim.
    # Each subsequent cancellation deferral must preserve that existing retry count.
    previous_failures = (await job_row(job_id)).failed_attempts
    # Cancellation state cannot be established while this marker stands.
    call_id = f"batch_{job_id}"
    assert await queue_call_cancellation(
        call_id, tenant=state.tenant, user_id=state.owner, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE
    )
    for _attempt in range(INTERNAL_WAKE_JOB_MAX_ATTEMPTS + 1):
        await run_queued_jobs(state)
        row = await job_row(job_id)
        assert (row.status, row.failed_attempts) == ("queued", previous_failures)
        assert state.provider_calls == []
        await make_runnable(job_id)

    # Once cancellation state is available again, the parent is notified.
    redis = await get_shared_redis()
    await redis.delete(_cancel_key(call_id))
    await run_queued_jobs(state)
    assert (await job_row(job_id)).status == "completed"
    assert len(state.provider_calls) == 1


async def test_full_wake_capacity_defers_only_after_admission_and_never_waits(completion_intent):
    """Fix 2: a saturated interim-wake semaphore defers the wake instead of queueing behind it."""
    state = completion_intent
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id
    slot = interim_wake_slot()
    held = [await slot.acquire() for _ in range(interim_wake_concurrency())]
    try:
        result = await ask_parent(state, child_call_id, ownership, root)
        await asyncio.wait_for(drain_background_tasks(timeout=30), timeout=30)
        wake = await wake_job(job_id, result)
        row = await job_row(wake["id"])
        assert (row.status, row.failed_attempts) == ("queued", 0) and row.run_after is not None
        assert state.provider_calls == []
        # The deferred wake released the root turn it had been admitted to.
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid, acquisition_timeout_seconds=0):
            pass
    finally:
        for _ in held:
            slot.release()
    await make_runnable(wake["id"])
    await run_queued_jobs(state)
    assert (await job_row(wake["id"])).status == "completed"


async def test_busy_root_turn_defers_the_wake_without_holding_capacity(completion_intent):
    """Fix 2: a wake never holds the global slot while another owner keeps the root turn."""
    state = completion_intent
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id
    holder = await acquire_root_turn(state.cid, "human-turn")
    assert holder is not None
    try:
        result = await ask_parent(state, child_call_id, ownership, root)
        await asyncio.wait_for(drain_background_tasks(timeout=30), timeout=15)
        wake = await wake_job(job_id, result)
        row = await job_row(wake["id"])
        assert (row.status, row.failed_attempts) == ("queued", 0)
        assert interim_wake_slot()._value == interim_wake_concurrency()
        assert state.provider_calls == []
    finally:
        await release_root_turn(holder.authority)


async def test_validation_takes_job_claim_before_root_authority(completion_intent, monkeypatch):
    """The actual validation and a competing job->lease writer cannot deadlock."""
    state = completion_intent
    job_id = await queue_follow_up(state, state.payload)
    ownership = await job_store.mark_processing(job_id)
    assert ownership is not None
    request = background_follow_up_jobs.BackgroundFollowUpPayload.model_validate(
        (await job_store.get_status(job_id))["metadata"]["config"]
    )
    job_held = asyncio.Event()
    validation_started = asyncio.Event()
    lock_claim = background_follow_up_jobs.lock_processing_claim_in_session

    async def observe_claim_lock(session, claimed_ownership):
        if claimed_ownership.job_id == job_id:
            validation_started.set()
        return await lock_claim(session, claimed_ownership)

    monkeypatch.setattr(background_follow_up_jobs, "lock_processing_claim_in_session", observe_claim_lock)

    async def cancelling_writer() -> None:
        async with get_async_session() as session, session.begin():
            await session.execute(sa.text("SELECT 1 FROM batch_jobs WHERE id=:id FOR UPDATE"), {"id": job_id})
            job_held.set()
            await validation_started.wait()
            await session.execute(
                sa.text("SELECT 1 FROM conversation_root_turn_leases WHERE conversation_id=:cid FOR UPDATE"),
                {"cid": state.cid},
            )

    run = await ConversationService.create_run(
        conversation_id=state.cid, root_call_id=f"validation_{state.cid}", user_id=state.owner, message_id=None
    )
    async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid, run_id=run.id) as lease:
        with bind_root_turn(lease):
            writer = asyncio.create_task(cancelling_writer())
            await job_held.wait()
            # This is the actual persisted claim, not a fabricated component
            # ownership value. Its fence takes the claim before the root scope.
            try:
                with job_claim.job_claim_scope(ownership):
                    await asyncio.wait_for(
                        background_follow_up_jobs._validate_completion_source(ownership, request), timeout=10
                    )
                    await asyncio.wait_for(writer, timeout=10)
                    await ConversationService.finalize_run(run.id, status="completed")
            finally:
                if not writer.done():
                    writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)


async def wake_budget_counts(state: CompletionIntent, job_id: str) -> tuple[int, int]:
    async with get_async_session() as session:
        aggregate = await session.scalar(
            sa.text("SELECT wake_count FROM conversation_wake_budgets WHERE conversation_id=:cid"), {"cid": state.cid}
        )
    child = (await job_store.get_status(job_id))["metadata"].get("child_message_wakes", 0)
    return int(aggregate or 0), child


async def set_child_wakes(job_id: str, count: int) -> None:
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE batch_jobs SET metadata=jsonb_set(metadata,'{child_message_wakes}',to_jsonb(CAST(:n AS int))) "
                "WHERE id=:id"
            ),
            {"id": job_id, "n": count},
        )


@pytest.mark.parametrize("exhausted", ["child", "conversation"])
async def test_rejected_wake_consumes_neither_budget(completion_intent, exhausted):
    """Fix 4: a rejection by either budget leaves both counters exactly as they were."""
    state = completion_intent
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id
    if exhausted == "child":
        await set_child_wakes(job_id, 12)
    else:
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text("""
                INSERT INTO conversation_wake_budgets(conversation_id,wake_count,expires_at)
                VALUES(:cid,:count,clock_timestamp()+interval '960 seconds')
            """),
                {"cid": state.cid, "count": conversation_wake_budget()},
            )
    before = await wake_budget_counts(state, job_id)

    result = await ask_parent(state, child_call_id, ownership, root)

    assert result["sent"] is False
    assert await wake_budget_counts(state, job_id) == before
    with bound_scope_partition(state.partition):
        db = await get_database()
        assert [
            part
            for part in await ConversationCallStore(db).get_parts_by_call_id(child_call_id)
            if part.part_type == "agent_text"
        ] == []


async def test_failed_publication_consumes_neither_budget(completion_intent):
    """Fix 4: a publication that never commits returns both reserved wakes."""
    state = completion_intent
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id
    before = await wake_budget_counts(state, job_id)
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "CREATE FUNCTION reject_child_wake() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'outbox unavailable'; END $$"
            )
        )
        await session.execute(
            sa.text(
                "CREATE TRIGGER reject_child_wake BEFORE INSERT ON persistence_outbox FOR EACH ROW "
                "WHEN (NEW.handler = 'trigger_child_message_wake') EXECUTE FUNCTION reject_child_wake()"
            )
        )
    try:
        with pytest.raises(Exception, match="outbox unavailable"):
            await ask_parent(state, child_call_id, ownership, root)
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(sa.text("DROP TRIGGER reject_child_wake ON persistence_outbox"))
            await session.execute(sa.text("DROP FUNCTION reject_child_wake()"))
    assert await wake_budget_counts(state, job_id) == before

    result = await ask_parent(state, child_call_id, ownership, root)
    assert result["sent"] is True
    assert await wake_budget_counts(state, job_id) == (before[0] + 1, before[1] + 1)
    await drain_background_tasks(timeout=30)
    assert child_message_wake_job_id(child_job_id=job_id, message_part_id=result["message_part_id"])
