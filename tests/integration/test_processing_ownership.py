"""Production-shaped regressions for durable processing ownership.

These tests intentionally execute migrated PostgreSQL state transitions. They
protect failures that SQL-string and mock-call tests cannot observe.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from framework.batch import job_store
from framework.batch.async_job_recovery import recover_stale_async_jobs
from framework.batch.job_store import (
    FAIL_ON_STALE_RECOVERY_POLICY,
    SELF_MANAGED_JOB_MARKER,
    BatchJobAlreadyExists,
    BatchJobClaimLost,
    BatchJobOwnership,
    JobMetadata,
    RetryProcessingOutcome,
    checkpoint_provider_batch_submission_intent,
    claim_submitted_provider_jobs,
    complete_provider_batch_poll,
    create_claimed_job,
    create_job,
    fail_queued_job_if_generation,
    mark_cancelled,
    mark_completed,
    mark_failed,
    mark_processing,
    mark_provider_batch_submitted,
    recover_stale_batch_jobs,
    refresh_processing_lease,
    reset_failed_job_to_queued,
    retry_processing_job,
    save_results,
)
from framework.batch.provider_batch_recovery import (
    ProviderBatchRecoveryConflictError,
    ProviderBatchRecoveryNotFoundError,
    attach_provider_batch_submission,
    list_ambiguous_provider_batch_submissions,
)
from framework.database.connection import get_database
from tests.utils.real_data_factory import RealTestDataFactory

_TEST_USER_ID = RealTestDataFactory.create_unique_id("claim-owner")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.fixture
async def batch_job_id(processing_tenant: str):
    job_id = RealTestDataFactory.create_unique_id("claim-fencing")
    yield job_id
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM batch_jobs WHERE id IN (:job_id, :duplicate_id)"),
            {"job_id": job_id, "duplicate_id": f"{job_id}-duplicate"},
        )
        await session.commit()


async def _create_job(job_id: str, *, execution_mode: str = "local") -> None:
    config = {"execution_mode": execution_mode}
    if execution_mode == "provider_batch":
        config["model"] = "openai/gpt-5"
    await create_job(
        job_id,
        _TEST_USER_ID,
        [{"value": "input"}],
        JobMetadata(
            operation="completion",
            tenant_id=os.environ["TENANT"],
            config=config,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["own_completion", "replacement_completion", "status_unavailable"])
async def test_heartbeat_only_allows_its_own_finished_attempt(
    batch_job_id: str, monkeypatch: pytest.MonkeyPatch, settlement: str
) -> None:
    from framework.batch import processor

    await _create_job(batch_job_id)
    original = await mark_processing(batch_job_id)
    assert original is not None
    winner = original
    if settlement != "own_completion":
        await _expire(batch_job_id)
        await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"])
        winner = await mark_processing(batch_job_id)
        assert winner is not None
    assert await mark_completed(winner)

    async def unavailable(*_args):
        raise ConnectionError("terminal status lookup unavailable")

    if settlement == "status_unavailable":
        monkeypatch.setattr(processor, "processing_attempt_finished", unavailable)
    work = asyncio.create_task(asyncio.Event().wait())
    try:
        await asyncio.gather(
            processor._heartbeat_processing_lease(
                ownership=original,
                role="ownership-proof",
                stop_event=asyncio.Event(),
                protected_task=work,
                interval_seconds=0.001,
            ),
            return_exceptions=True,
        )
        await asyncio.sleep(0)
        assert work.cancelled() is (settlement != "own_completion")
        assert (await _job_row(batch_job_id))["status"] == "completed"
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.asyncio
async def test_claimed_creation_translates_idempotency_race_to_domain_error(
    batch_job_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous inserts surface one domain conflict, never a driver error."""
    metadata = JobMetadata(
        operation="conversation_compression",
        tenant_id=os.environ["TENANT"],
        idempotency_key=f"claim-fencing-idempotency-{batch_job_id}",
        config={"managed_by": "request_task"},
    )
    insert_barrier = asyncio.Barrier(2)
    create_job_in_session = job_store.create_job_in_session

    async def create_after_both_transactions_arrive(*args, **kwargs):
        await insert_barrier.wait()
        return await create_job_in_session(*args, **kwargs)

    monkeypatch.setattr(job_store, "create_job_in_session", create_after_both_transactions_arrive)
    outcomes = await asyncio.gather(
        create_claimed_job(batch_job_id, _TEST_USER_ID, [{"value": "input"}], metadata),
        create_claimed_job(f"{batch_job_id}-duplicate", _TEST_USER_ID, [{"value": "input"}], metadata),
        return_exceptions=True,
    )
    ownerships = [outcome for outcome in outcomes if isinstance(outcome, BatchJobOwnership)]
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, BatchJobAlreadyExists)]
    assert len(ownerships) == 1
    assert len(conflicts) == 1
    assert isinstance(conflicts[0].__cause__, sa.exc.IntegrityError)

    db = await get_database()
    async with db.async_session_factory() as session:
        jobs = await session.scalar(
            sa.text(
                """
                SELECT COUNT(*)
                FROM batch_jobs
                WHERE metadata->>'idempotency_key' = :idempotency_key
                """
            ),
            {"idempotency_key": metadata.idempotency_key},
        )
        items = await session.scalar(
            sa.text(
                """
                SELECT COUNT(*)
                FROM batch_job_items
                WHERE job_id IN (:job_id, :duplicate_id)
                """
            ),
            {"job_id": batch_job_id, "duplicate_id": f"{batch_job_id}-duplicate"},
        )
    assert jobs == 1
    assert items == 1


async def _expire(job_id: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at = :expired WHERE id = :job_id"),
            {"job_id": job_id, "expired": datetime.now(timezone.utc) - timedelta(seconds=1)},
        )
        await session.commit()


async def _job_row(job_id: str):
    db = await get_database()
    async with db.async_session_factory() as session:
        return (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT status, claim_token, claim_generation, failed_attempts, total_items,
                           lease_expires_at, heartbeat_at,
                           processed_items, abandonment_reason, metadata
                    FROM batch_jobs
                    WHERE id = :job_id
                    """
                    ),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one()
        )


@pytest.mark.asyncio
async def test_reclaimed_job_rejects_every_old_claim_mutation(batch_job_id: str) -> None:
    """A worker from attempt A cannot mutate attempt B after expiry/reclaim."""
    await _create_job(batch_job_id)
    claim_a = await mark_processing(batch_job_id)
    assert claim_a is not None
    await _expire(batch_job_id)
    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    assert not await fail_queued_job_if_generation(
        job_id=batch_job_id,
        claim_generation=claim_a.generation - 1,
        error="stale dispatch failure",
    )
    assert (await _job_row(batch_job_id))["status"] == "queued"
    claim_b = await mark_processing(batch_job_id)
    assert claim_b is not None
    assert claim_b.token != claim_a.token
    assert claim_b.generation == claim_a.generation + 1

    before = dict(await _job_row(batch_job_id))
    assert await refresh_processing_lease(claim_a) is None
    assert await retry_processing_job(claim_a, "stale", max_attempts=1) is RetryProcessingOutcome.CLAIM_LOST
    assert not await mark_provider_batch_submitted(claim_a, {"provider_batch_id": "external-1"})
    assert not await mark_completed(claim_a)
    assert not await mark_failed(claim_a, "stale")
    after = dict(await _job_row(batch_job_id))
    assert after == before


@pytest.mark.asyncio
async def test_evaluation_run_job_without_run_id_is_rejected_at_enqueue(batch_job_id: str) -> None:
    """Fails when an evaluation job that names no run is queued, where only generic job failure could end it."""
    with pytest.raises(ValueError, match=r"config\.run_id"):
        await create_job(
            batch_job_id,
            _TEST_USER_ID,
            [{"value": "input"}],
            JobMetadata(operation="evaluation_run", tenant_id=os.environ["TENANT"], config={}),
        )

    db = await get_database()
    async with db.async_session_factory() as session:
        queued = await session.scalar(sa.text("SELECT count(*) FROM batch_jobs WHERE id = :id"), {"id": batch_job_id})
    assert queued == 0


@pytest.mark.asyncio
async def test_failed_goal_wake_requeues_once_for_same_actor_and_fences_previous_claim(batch_job_id: str) -> None:
    metadata = JobMetadata(
        operation="goal_progress_follow_up",
        idempotency_key=batch_job_id,
        config={"reason_key": "deadline_overdue"},
        tenant_id=os.environ["TENANT"],
    )

    async def enqueue(actor: str = _TEST_USER_ID):
        return await create_job(batch_job_id, actor, [], metadata, retry_failed=True)

    assert await enqueue() is None
    original = await mark_processing(batch_job_id)
    assert original and await mark_failed(original, "wake interrupted")
    with pytest.raises(ValueError, match="different ownership"):
        await enqueue("another-editor")
    outcomes = await asyncio.gather(enqueue(), enqueue())
    assert [row["status"] for row in outcomes if row is not None] == ["queued"]
    assert outcomes.count(None) == 1
    retry = await mark_processing(batch_job_id)
    assert retry and retry.generation > original.generation
    assert not await mark_completed(original)
    assert await mark_completed(retry)
    assert (await enqueue())["status"] == "completed"


@pytest.mark.asyncio
async def test_concurrent_workers_can_claim_a_queued_job_only_once(batch_job_id: str) -> None:
    """Two replicas racing on one queued row cannot both obtain processing ownership."""
    await _create_job(batch_job_id)

    first, second = await asyncio.gather(
        mark_processing(batch_job_id),
        mark_processing(batch_job_id),
    )
    claims = [claim for claim in (first, second) if claim is not None]

    assert len(claims) == 1
    assert await mark_completed(claims[0])


@pytest.mark.asyncio
async def test_heartbeat_renews_same_claim_and_prevents_recovery(batch_job_id: str) -> None:
    """A healthy heartbeat extends persisted expiry without minting a new attempt."""
    await _create_job(batch_job_id)
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    claimed_row = await _job_row(batch_job_id)
    lease_duration = claimed_row["lease_expires_at"] - claimed_row["heartbeat_at"]

    renewed = await refresh_processing_lease(claim)
    assert renewed is not None
    assert renewed.job_id == claim.job_id
    assert renewed.token == claim.token
    assert renewed.generation == claim.generation
    assert renewed.lease_expires_at >= claim.lease_expires_at

    row = await _job_row(batch_job_id)
    assert row["heartbeat_at"] is not None
    assert row["lease_expires_at"] - row["heartbeat_at"] == lease_duration
    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 0
    assert (await _job_row(batch_job_id))["claim_token"] == claim.token


@pytest.mark.asyncio
async def test_blocked_lease_renewal_stops_work_by_the_claim_deadline(batch_job_id: str) -> None:
    await _create_job(batch_job_id)
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE batch_jobs SET heartbeat_at=now(), lease_expires_at=now()+interval '1 second' WHERE id=:id"
            ),
            {"id": batch_job_id},
        )
    claim = await refresh_processing_lease(claim)
    assert claim is not None
    async with db.async_session_factory() as locker, locker.begin():
        await locker.execute(sa.text("SELECT id FROM batch_jobs WHERE id=:id FOR UPDATE"), {"id": batch_job_id})
        with pytest.raises(BatchJobClaimLost, match="could not be verified"):
            await job_store.run_with_processing_lease(asyncio.sleep(2), claim, interval_seconds=0.01)


@pytest.mark.asyncio
async def test_skewed_worker_clocks_cannot_shift_queue_deadlines_or_revive_an_expired_claim(
    batch_job_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class WorkerClock(datetime):
        skew = timedelta(days=1)

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.skew

    tenant = os.environ["TENANT"]
    monkeypatch.setattr(job_store, "datetime", WorkerClock)
    await _create_job(batch_job_id)
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    assert abs(claim.lease_expires_at - datetime.now(timezone.utc) - timedelta(minutes=30)) < timedelta(seconds=10)
    assert await recover_stale_batch_jobs(tenant_id=tenant) == 0

    WorkerClock.skew = -timedelta(days=1)
    assert await job_store.defer_processing_job(claim, "capacity busy", delay_seconds=60)
    WorkerClock.skew = timedelta(days=1)
    assert all(row["id"] != batch_job_id for row in await job_store.get_pending_jobs(tenant))
    assert await mark_processing(batch_job_id) is None
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after = statement_timestamp() WHERE id = :id"), {"id": batch_job_id}
        )
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    await _expire(batch_job_id)
    WorkerClock.skew = -timedelta(days=1)
    assert await refresh_processing_lease(claim) is None
    assert await recover_stale_batch_jobs(tenant_id=tenant) == 1
    assert (await _job_row(batch_job_id))["status"] == "queued"


@pytest.mark.asyncio
async def test_stale_recovery_skips_locked_candidate(batch_job_id: str) -> None:
    """A recovery worker skips a candidate locked by another transaction."""
    second_job_id = f"{batch_job_id}-duplicate"
    await _create_job(batch_job_id)
    await _create_job(second_job_id)
    assert await mark_processing(batch_job_id) is not None
    assert await mark_processing(second_job_id) is not None
    await _expire(batch_job_id)
    await _expire(second_job_id)

    lock_acquired = asyncio.Barrier(2)
    release_lock = asyncio.Event()
    db = await get_database()

    async def hold_first_candidate_lock() -> None:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("SELECT id FROM batch_jobs WHERE id = :job_id FOR UPDATE"),
                {"job_id": batch_job_id},
            )
            await lock_acquired.wait()
            await release_lock.wait()

    lock_holder = asyncio.create_task(hold_first_candidate_lock())
    await lock_acquired.wait()
    try:
        recovered = await asyncio.wait_for(
            recover_stale_batch_jobs(tenant_id=os.environ["TENANT"], limit=1),
            timeout=5,
        )
        assert recovered == 1
        assert (await _job_row(batch_job_id))["status"] == "processing"
        assert (await _job_row(second_job_id))["status"] == "queued"
    finally:
        release_lock.set()
        await lock_holder


@pytest.mark.asyncio
async def test_database_rejects_processing_row_without_complete_claim(batch_job_id: str) -> None:
    """No code path may manufacture processing state without all typed claim facts."""
    await _create_job(batch_job_id)
    db = await get_database()
    async with db.async_session_factory() as session:
        with pytest.raises(sa.exc.IntegrityError):
            await session.execute(
                sa.text("UPDATE batch_jobs SET status = 'processing' WHERE id = :job_id"),
                {"job_id": batch_job_id},
            )
        await session.rollback()

    row = await _job_row(batch_job_id)
    assert row["status"] == "queued"
    assert row["claim_token"] is None


@pytest.mark.asyncio
async def test_reclaimed_job_rejects_old_claim_item_writes_atomically(batch_job_id: str) -> None:
    """The header fence is locked and checked before any item or counter write."""
    await _create_job(batch_job_id)
    claim_a = await mark_processing(batch_job_id)
    assert claim_a is not None
    await _expire(batch_job_id)
    await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"])
    claim_b = await mark_processing(batch_job_id)
    assert claim_b is not None

    with pytest.raises(BatchJobClaimLost):
        await save_results(claim_a, [{"index": 0, "success": True, "result": {"wrong": True}, "error": None}])

    db = await get_database()
    async with db.async_session_factory() as session:
        item = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT status, result, processed_at
                        FROM batch_job_items
                        WHERE job_id = :job_id AND item_index = 0
                        """
                    ),
                    {"job_id": batch_job_id},
                )
            )
            .mappings()
            .one()
        )
    assert dict(item) == {"status": "pending", "result": None, "processed_at": None}
    assert (await _job_row(batch_job_id))["processed_items"] == 0

    await save_results(claim_b, [{"index": 0, "success": True, "result": {"right": True}, "error": None}])
    assert await mark_completed(claim_b)


@pytest.mark.asyncio
async def test_result_publication_serializes_concurrent_cancellation(
    batch_job_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation waits for an in-flight owned publication, then wins terminal state."""
    await _create_job(batch_job_id)
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    publication_locked = asyncio.Event()
    release_publication = asyncio.Event()
    write_results = job_store._write_results_in_session

    async def paused_write_results(*args, **kwargs):
        publication_locked.set()
        await release_publication.wait()
        await write_results(*args, **kwargs)

    monkeypatch.setattr(job_store, "_write_results_in_session", paused_write_results)
    publication = asyncio.create_task(
        save_results(claim, [{"index": 0, "success": True, "result": {"published": True}, "error": None}])
    )
    await asyncio.wait_for(publication_locked.wait(), timeout=2)
    try:
        db = await get_database()
        with pytest.raises(sa.exc.DBAPIError) as lock_error:
            async with db.async_session_factory() as competing_session, competing_session.begin():
                await competing_session.execute(
                    sa.text("SELECT id FROM batch_jobs WHERE id = :job_id FOR UPDATE NOWAIT"),
                    {"job_id": batch_job_id},
                )
        assert getattr(lock_error.value.orig, "sqlstate", None) == "55P03"
    finally:
        release_publication.set()
        await publication

    assert await mark_cancelled(batch_job_id, "test cancellation")

    async with db.async_session_factory() as session:
        item_status = await session.scalar(
            sa.text("SELECT status FROM batch_job_items WHERE job_id = :job_id AND item_index = 0"),
            {"job_id": batch_job_id},
        )
    row = await _job_row(batch_job_id)
    assert row["status"] == "cancelled"
    assert row["claim_token"] is None
    assert row["processed_items"] == 1
    assert item_status == "completed"


@pytest.mark.asyncio
async def test_cancelled_job_rejects_late_item_publication(batch_job_id: str) -> None:
    """A worker cannot publish an item after cancellation revokes its claim."""
    await _create_job(batch_job_id)
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    assert await mark_cancelled(batch_job_id, "test cancellation")

    with pytest.raises(BatchJobClaimLost):
        await save_results(claim, [{"index": 0, "success": True, "result": {"late": True}, "error": None}])

    db = await get_database()
    async with db.async_session_factory() as session:
        item_status = await session.scalar(
            sa.text("SELECT status FROM batch_job_items WHERE job_id = :job_id AND item_index = 0"),
            {"job_id": batch_job_id},
        )
    assert (await _job_row(batch_job_id))["status"] == "cancelled"
    assert item_status == "cancelled"


@pytest.mark.asyncio
async def test_preclaim_failure_terminalizes_the_observed_queued_generation(batch_job_id: str) -> None:
    await _create_job(batch_job_id)

    assert await fail_queued_job_if_generation(
        job_id=batch_job_id,
        claim_generation=0,
        error="preclaim failure",
    )

    row = await _job_row(batch_job_id)
    assert row["status"] == "failed"
    assert row["claim_generation"] == 0
    assert row["processed_items"] == row["total_items"]
    async with (await get_database()).async_session_factory() as session:
        item = (
            await session.execute(
                sa.text("SELECT status, error FROM batch_job_items WHERE job_id = :job_id AND item_index = 0"),
                {"job_id": batch_job_id},
            )
        ).one()
    assert item.status == "failed"
    assert item.error == "preclaim failure"


@pytest.mark.asyncio
async def test_stale_preclaim_failure_cannot_terminalize_a_requeued_generation(batch_job_id: str) -> None:
    await _create_job(batch_job_id)
    ownership = await mark_processing(batch_job_id)
    assert ownership is not None
    assert await retry_processing_job(ownership, "retryable failure", max_attempts=3) is RetryProcessingOutcome.REQUEUED

    assert not await fail_queued_job_if_generation(
        job_id=batch_job_id,
        claim_generation=0,
        error="stale preclaim failure",
    )

    row = await _job_row(batch_job_id)
    assert row["status"] == "queued"
    assert row["claim_generation"] == 1
    assert row["failed_attempts"] == 1


@pytest.mark.asyncio
async def test_retry_budget_is_independent_from_claim_generation(batch_job_id: str) -> None:
    """Retries consume failure budget; lease recovery only changes attempt identity."""
    await _create_job(batch_job_id)
    claim_1 = await mark_processing(batch_job_id)
    assert claim_1 is not None
    assert (
        await retry_processing_job(claim_1, "first", max_attempts=4, retry_backoff_seconds=30)
        is RetryProcessingOutcome.REQUEUED
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after = NOW() - INTERVAL '1 second' WHERE id = :job_id"),
            {"job_id": batch_job_id},
        )
        await session.commit()
    claim_2 = await mark_processing(batch_job_id)
    assert claim_2 is not None
    await _expire(batch_job_id)
    await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"])
    row = await _job_row(batch_job_id)
    assert row["failed_attempts"] == 1
    claim_3 = await mark_processing(batch_job_id)
    assert claim_3 is not None
    assert claim_3.generation == claim_2.generation + 1


@pytest.mark.asyncio
async def test_reset_failed_job_restores_retry_budget_without_resetting_attempt_identity(batch_job_id: str) -> None:
    await _create_job(batch_job_id)
    claim_1 = await mark_processing(batch_job_id)
    assert claim_1 is not None
    assert await retry_processing_job(claim_1, "first", max_attempts=2) is RetryProcessingOutcome.REQUEUED
    claim_2 = await mark_processing(batch_job_id)
    assert claim_2 is not None
    assert await retry_processing_job(claim_2, "budget exhausted", max_attempts=2) is RetryProcessingOutcome.EXHAUSTED
    assert await mark_failed(claim_2, "budget exhausted")

    metadata = JobMetadata(
        operation="completion",
        tenant_id=os.environ["TENANT"],
        config={"execution_mode": "local"},
    )
    assert await reset_failed_job_to_queued(
        job_id=batch_job_id,
        user_id=_TEST_USER_ID,
        items=[{"value": "replay"}],
        metadata=metadata,
    )
    replay_claim = await mark_processing(batch_job_id)
    assert replay_claim is not None
    assert replay_claim.generation == claim_2.generation + 1
    assert await retry_processing_job(replay_claim, "fresh retry", max_attempts=2) is RetryProcessingOutcome.REQUEUED


_CHARGE_PLAN = {"schema": "agentflow.provider_charge_plan.v1", "rate_card_id": "rate-card-1"}
# The job store only persists the admitted attempt's reference; admission itself is
# covered by test_provider_batch_admission.
_DISPATCH_ATTEMPT = {"attempt_id": "00000000-0000-0000-0000-000000000001", "usage_event_key": "provider_batch_usage"}


@pytest.mark.asyncio
async def test_expired_provider_handoff_is_failed_as_ambiguous_not_resubmitted(batch_job_id: str) -> None:
    """Unknown external acceptance must never become an automatic second submission."""
    await _create_job(batch_job_id, execution_mode="provider_batch")
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    charge_plan = {"schema": "agentflow.provider_charge_plan.v1", "rate_card_id": "rate-card-1"}
    assert await checkpoint_provider_batch_submission_intent(
        claim,
        provider="openai",
        model="openai/gpt-5",
        item_count=1,
        request_digest="0" * 64,
        execution_charge_plan=charge_plan,
        dispatch_attempt=_DISPATCH_ATTEMPT,
    )
    await _expire(batch_job_id)

    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    row = await _job_row(batch_job_id)
    assert row["status"] == "submission_unknown"
    assert row["abandonment_reason"] == "provider_submission_outcome_unknown"
    assert row["metadata"]["provider_batch_submission"]["agentflow_execution_charge_plan"] == charge_plan
    assert row["metadata"]["provider_batch_submission"]["agentflow_dispatch_attempt"] == _DISPATCH_ATTEMPT
    assert await mark_processing(batch_job_id) is None


@pytest.mark.asyncio
async def test_provider_job_without_submission_checkpoint_is_safely_requeued(batch_job_id: str) -> None:
    await _create_job(batch_job_id, execution_mode="provider_batch")
    assert await mark_processing(batch_job_id) is not None
    await _expire(batch_job_id)

    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    row = await _job_row(batch_job_id)
    assert row["status"] == "queued"
    assert row["abandonment_reason"] == "lease_expired"


@pytest.mark.asyncio
async def test_ambiguous_provider_handoff_can_be_attached_and_polled_exactly_once(
    batch_job_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.batch import provider_batch_recovery

    await _create_job(batch_job_id, execution_mode="provider_batch")
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    assert await checkpoint_provider_batch_submission_intent(
        claim,
        provider="openai",
        model="openai/gpt-5",
        item_count=1,
        request_digest="0" * 64,
        execution_charge_plan=_CHARGE_PLAN,
        dispatch_attempt=_DISPATCH_ATTEMPT,
    )
    await _expire(batch_job_id)
    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1

    pending, total = await list_ambiguous_provider_batch_submissions(
        tenant_id=os.environ["TENANT"],
        limit=10,
        offset=0,
    )
    assert total == 1
    assert pending[0]["job_id"] == batch_job_id
    assert pending[0]["correlation_id"] == batch_job_id

    monkeypatch.setattr(
        provider_batch_recovery,
        "verify_provider_batch_attachment",
        AsyncMock(
            return_value={
                "provider_status": "in_progress",
                "provider_correlation_id": batch_job_id,
                "verified_item_count": 1,
            }
        ),
    )

    expected = {"job_id": batch_job_id, "status": "submitted"}
    assert (
        await attach_provider_batch_submission(
            tenant_id=os.environ["TENANT"],
            job_id=batch_job_id,
            provider_batch_id="batch-provider-123",
            evidence_reference="provider-dashboard/batches/batch-provider-123",
            actor_user_id=_TEST_USER_ID,
            actor_principal_kind="human",
        )
        == expected
    )
    assert (
        await attach_provider_batch_submission(
            tenant_id=os.environ["TENANT"],
            job_id=batch_job_id,
            provider_batch_id="batch-provider-123",
            evidence_reference="provider-dashboard/batches/batch-provider-123",
            actor_user_id=_TEST_USER_ID,
            actor_principal_kind="human",
        )
        == expected
    )
    with pytest.raises(ProviderBatchRecoveryNotFoundError):
        await attach_provider_batch_submission(
            tenant_id="another-tenant",
            job_id=batch_job_id,
            provider_batch_id="batch-provider-123",
            evidence_reference="provider-dashboard/batches/batch-provider-123",
            actor_user_id=_TEST_USER_ID,
            actor_principal_kind="human",
        )

    duplicate_job_id = f"{batch_job_id}-duplicate"
    await _create_job(duplicate_job_id, execution_mode="provider_batch")
    duplicate_claim = await mark_processing(duplicate_job_id)
    assert duplicate_claim is not None
    assert await checkpoint_provider_batch_submission_intent(
        duplicate_claim,
        provider="openai",
        model="openai/gpt-5",
        item_count=1,
        request_digest="1" * 64,
        execution_charge_plan=_CHARGE_PLAN,
        dispatch_attempt=_DISPATCH_ATTEMPT,
    )
    await _expire(duplicate_job_id)
    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    with pytest.raises(ProviderBatchRecoveryConflictError, match="already attributed"):
        await attach_provider_batch_submission(
            tenant_id=os.environ["TENANT"],
            job_id=duplicate_job_id,
            provider_batch_id="batch-provider-123",
            evidence_reference="provider-dashboard/batches/batch-provider-123",
            actor_user_id=_TEST_USER_ID,
            actor_principal_kind="human",
        )

    db = await get_database()
    async with db.async_session_factory() as session:
        job = (
            (
                await session.execute(
                    sa.text("SELECT status, processed_items, metadata FROM batch_jobs WHERE id = :job_id"),
                    {"job_id": batch_job_id},
                )
            )
            .mappings()
            .one()
        )
        item = (
            (
                await session.execute(
                    sa.text("SELECT status, error, processed_at FROM batch_job_items WHERE job_id = :job_id"),
                    {"job_id": batch_job_id},
                )
            )
            .mappings()
            .one()
        )
        audit_count = await session.scalar(
            sa.text(
                "SELECT count(*) FROM admin_audit_events "
                "WHERE resource_type = 'provider_batch_submission' AND resource_id = :job_id"
            ),
            {"job_id": batch_job_id},
        )
    assert job["status"] == "submitted"
    assert job["processed_items"] == 0
    assert job["metadata"]["provider_batch"]["provider_batch_id"] == "batch-provider-123"
    assert "provider_batch_submission" not in job["metadata"]
    assert dict(item) == {"status": "pending", "error": None, "processed_at": None}
    assert audit_count == 1


@pytest.mark.asyncio
async def test_async_recovery_requeues_unfinished_attempt_and_fences_old_worker(batch_job_id: str) -> None:
    await create_job(
        batch_job_id,
        _TEST_USER_ID,
        [{"value": "input"}],
        JobMetadata(
            operation="tool_async",
            tenant_id=os.environ["TENANT"],
            config={"tool_call_id": f"missing-part-{batch_job_id}"},
        ),
    )
    claim_a = await mark_processing(batch_job_id)
    assert claim_a is not None
    await _expire(batch_job_id)

    assert await recover_stale_async_jobs(tenant_id=os.environ["TENANT"]) == 1
    assert (await _job_row(batch_job_id))["abandonment_reason"] == "lease_expired"
    assert not await fail_queued_job_if_generation(
        job_id=batch_job_id,
        claim_generation=claim_a.generation - 1,
        error="stale dispatch failure",
    )
    assert (await _job_row(batch_job_id))["status"] == "queued"
    claim_b = await mark_processing(batch_job_id)
    assert claim_b is not None
    assert claim_b.generation == claim_a.generation + 1
    assert not await mark_completed(claim_a)


@pytest.mark.asyncio
async def test_reclaimed_sub_agent_settles_only_unowned_nested_requests(processing_tenant: str) -> None:
    """A reclaimed child retires interrupted waits without overwriting durable completions or siblings."""
    from uuid import uuid4

    from framework.batch.job_store import (
        TOOL_ASYNC_JOB_ID_PREFIX,
        async_job_id as build_async_job_id,
        sub_agent_async_job_id,
    )
    from framework.database.base import ConversationPartData
    from framework.execution.root_turn import hold_root_turn
    from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from framework.services.conversation_root_turn_service import bind_root_turn
    from framework.services.conversation_service import ConversationService
    from framework.services.execution_contract import build_execution_response_part_id
    from framework.services.execution_service import ExecutionService
    from framework.services.outbox_handler_names import HANDLER_COMPLETE_EXECUTION_PART
    from framework.services.outbox_handlers import register_default_outbox_handlers
    from framework.services.outbox_service import _apply_with_claim, enqueue_outbox

    register_default_outbox_handlers()
    db = await get_database()
    conversation_id: str | None = None
    job_ids: list[str] = []
    outbox_ids: list[str] = []
    try:
        conversation = await ConversationService.create_conversation(
            owner_user_id=_TEST_USER_ID,
            title="Reclaimed nested settlement",
        )
        conversation_id = conversation.id
        child_call_id = f"child_{uuid4().hex}"

        async def start_nested_request(
            label: str,
            *,
            parent_call_id: str,
            root_id: str,
            tool_name: str = "test_tool",
        ):
            call_id = f"{label}_{uuid4().hex}"
            return await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                tool_name=tool_name,
                part_type="tool_request",
                input_data={"label": label},
                parent_call_id=parent_call_id,
                root_call_id=root_id,
                seq=await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1),
            )

        wrong_root_call_id = f"other_root_{uuid4().hex}"
        wrong_root_run = await ConversationService.create_run(
            conversation_id=conversation_id,
            root_call_id=wrong_root_call_id,
            user_id=_TEST_USER_ID,
        )
        async with hold_root_turn(
            tenant_id=processing_tenant,
            conversation_id=conversation_id,
            run_id=wrong_root_run.id,
        ) as wrong_root_lease:
            with bind_root_turn(wrong_root_lease):
                wrong_root = await start_nested_request(
                    "wrong_root",
                    parent_call_id=child_call_id,
                    root_id=wrong_root_call_id,
                )
                await ConversationService.finalize_run(wrong_root_run.id, status="completed")

        root_call_id = f"root_{uuid4().hex}"
        run = await ConversationService.create_run(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            user_id=_TEST_USER_ID,
        )

        async with hold_root_turn(
            tenant_id=processing_tenant,
            conversation_id=conversation_id,
            run_id=run.id,
        ) as lease:
            with bind_root_turn(lease):
                await ExecutionService.start_execution_part(
                    call_id=child_call_id,
                    conversation_id=conversation_id,
                    tool_name="ResearchAgent",
                    part_type="sub_agent_request",
                    input_data={"task": "Run nested work"},
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    seq=await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1),
                )
                child_job_id = sub_agent_async_job_id(conversation_id, child_call_id)
                job_ids.append(child_job_id)
                runtime_scope = RuntimeScopeSnapshot(
                    runtime_provider=None,
                    runtime_scope_path=(),
                    runtime_effective_config={"explicit_null": None},
                    runtime_context={"explicit_null": None},
                )
                child_claim = await create_claimed_job(
                    child_job_id,
                    _TEST_USER_ID,
                    [{"task": "Run nested work"}],
                    JobMetadata(
                        operation="sub_agent_async",
                        tenant_id=processing_tenant,
                        config={
                            "conversation_id": conversation_id,
                            "tool_call_id": child_call_id,
                            "tool_name": "ResearchAgent",
                            "parent_call_id": root_call_id,
                            "root_call_id": root_call_id,
                        },
                        runtime_scope_snapshot=runtime_scope,
                    ),
                )

                interrupted = await start_nested_request(
                    "interrupted",
                    parent_call_id=child_call_id,
                    root_id=root_call_id,
                    tool_name="message_parent",
                )
                assert interrupted.call_id != interrupted.parent_call_id
                finished = await start_nested_request("finished", parent_call_id=child_call_id, root_id=root_call_id)
                await ExecutionService.complete_execution_part(finished.id, output_data={"saved": True})
                finished_before = await db.get_conversation_part(
                    build_execution_response_part_id(finished.id), conversation_id=conversation_id
                )

                pending = await start_nested_request("pending", parent_call_id=child_call_id, root_id=root_call_id)
                pending_payload = {
                    # Current producers persist this exact payload under the protected envelope's `intent`.
                    "part_id": pending.id,
                    "output_data": {"saved": "by the pending intent"},
                    "error_info": None,
                    "status": "completed",
                    "extra_metadata": {"source": "durable_outbox"},
                    "completed_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                }
                pending_outbox_id = await enqueue_outbox(
                    HANDLER_COMPLETE_EXECUTION_PART,
                    pending_payload,
                    apply_inline=False,
                )
                outbox_ids.append(pending_outbox_id)
                async with db.async_session_factory() as session:
                    pending_envelope = await session.scalar(
                        sa.text("SELECT payload FROM persistence_outbox WHERE id::text = :id"),
                        {"id": pending_outbox_id},
                    )
                assert pending_envelope["intent"]["part_id"] == pending.id
                assert "conversation_id" not in pending_envelope["intent"]

                async_owned = await start_nested_request(
                    "async_owned", parent_call_id=child_call_id, root_id=root_call_id
                )
                independent_job_id = build_async_job_id(TOOL_ASYNC_JOB_ID_PREFIX, conversation_id, async_owned.call_id)
                job_ids.append(independent_job_id)
                independent_claim = await create_claimed_job(
                    independent_job_id,
                    _TEST_USER_ID,
                    [{"input": "independent work"}],
                    JobMetadata(
                        operation="tool_async",
                        tenant_id=processing_tenant,
                        config={
                            "conversation_id": conversation_id,
                            "tool_call_id": async_owned.call_id,
                            "tool_name": async_owned.tool_name,
                            "parent_call_id": child_call_id,
                            "root_call_id": root_call_id,
                        },
                    ),
                )

                other_child_call_id = f"other_child_{uuid4().hex}"
                other_child = await ExecutionService.start_execution_part(
                    call_id=other_child_call_id,
                    conversation_id=conversation_id,
                    tool_name="OtherAgent",
                    part_type="sub_agent_request",
                    input_data={"task": "Other child"},
                    parent_call_id=root_call_id,
                    root_call_id=root_call_id,
                    seq=await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1),
                )
                other_nested = await start_nested_request(
                    "other_nested", parent_call_id=other_child_call_id, root_id=root_call_id
                )
                child_message = ConversationPartData(
                    id=f"child_message_{uuid4().hex}",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1),
                    call_id=child_call_id,
                    parent_call_id=child_call_id,
                    root_call_id=root_call_id,
                    content="The durable question was already sent.",
                    status="completed",
                    extra_metadata={"message_kind": "child_agent_message", "message_mode": "send_and_wait"},
                )
                await db.create_conversation_part(child_message)
                await ConversationService.finalize_run(run.id, status="completed")

        await _expire(child_job_id)
        assert await recover_stale_async_jobs(tenant_id=processing_tenant) == 1
        child_job = await _job_row(child_job_id)
        assert child_job["status"] == "queued"
        assert child_job["metadata"]["runtime_scope_snapshot"] == runtime_scope.to_payload()
        assert not await mark_completed(child_claim)

        interrupted_request = await db.get_conversation_part(interrupted.id, conversation_id=conversation_id)
        interrupted_response = await db.get_conversation_part(
            build_execution_response_part_id(interrupted.id), conversation_id=conversation_id
        )
        assert interrupted_request.status == interrupted_response.status == "failed"
        assert interrupted_response.output_data is None
        assert interrupted_response.error_info == {
            "error_type": "ExecutionInterrupted",
            "message": "Tool execution interrupted when its owning worker lease expired.",
        }
        assert interrupted_response.extra_metadata == {"completed_at_source": "stale_recovery_sweep"}

        assert (
            await db.get_conversation_part(
                build_execution_response_part_id(finished.id), conversation_id=conversation_id
            )
            == finished_before
        )
        pending_before_replay = await db.get_conversation_part(pending.id, conversation_id=conversation_id)
        assert pending_before_replay.status == "running"
        assert (
            await db.get_conversation_part(
                build_execution_response_part_id(pending.id), conversation_id=conversation_id
            )
            is None
        )
        async_row = await _job_row(independent_job_id)
        assert async_row["status"] == "processing"
        assert str(async_row["claim_token"]) == str(independent_claim.token)
        assert (await db.get_conversation_part(async_owned.id, conversation_id=conversation_id)).status == "running"
        assert (await db.get_conversation_part(other_child.id, conversation_id=conversation_id)).status == "running"
        assert (await db.get_conversation_part(other_nested.id, conversation_id=conversation_id)).status == "running"
        assert (await db.get_conversation_part(wrong_root.id, conversation_id=conversation_id)).status == "running"
        assert (await db.get_conversation_part(child_message.id, conversation_id=conversation_id)).content == (
            "The durable question was already sent."
        )
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM persistence_outbox WHERE id::text = :id"),
                    {"id": pending_outbox_id},
                )
                == 1
            )

        assert await recover_stale_async_jobs(tenant_id=processing_tenant) == 0
        assert (
            await db.get_conversation_part(
                build_execution_response_part_id(interrupted.id), conversation_id=conversation_id
            )
            == interrupted_response
        )
        await _apply_with_claim(pending_outbox_id, HANDLER_COMPLETE_EXECUTION_PART, {})
        assert (await db.get_conversation_part(pending.id, conversation_id=conversation_id)).status == "completed"
        pending_response = await db.get_conversation_part(
            build_execution_response_part_id(pending.id), conversation_id=conversation_id
        )
        assert pending_response.status == "completed"
        assert pending_response.output_data == {"saved": "by the pending intent"}
        assert pending_response.error_info is None
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM persistence_outbox WHERE id::text = :id"),
                    {"id": pending_outbox_id},
                )
                == 0
            )
    finally:
        async with db.async_session_factory() as session:
            if outbox_ids:
                await session.execute(
                    sa.text("DELETE FROM persistence_outbox WHERE id::text = ANY(CAST(:ids AS TEXT[]))"),
                    {"ids": outbox_ids},
                )
            if job_ids:
                await session.execute(
                    sa.text("DELETE FROM batch_jobs WHERE id = ANY(CAST(:ids AS VARCHAR(255)[]))"),
                    {"ids": job_ids},
                )
            if conversation_id is not None:
                await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.commit()


@pytest.mark.asyncio
async def test_expired_self_managed_job_is_failed_not_replayed(batch_job_id: str) -> None:
    await create_job(
        batch_job_id,
        _TEST_USER_ID,
        [{"value": "input"}],
        JobMetadata(
            operation="conversation_compression",
            tenant_id=os.environ["TENANT"],
            config={"managed_by": SELF_MANAGED_JOB_MARKER},
        ),
    )
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    await _expire(batch_job_id)

    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    row = await _job_row(batch_job_id)
    assert row["status"] == "failed"
    assert row["processed_items"] == 1
    assert row["abandonment_reason"] == "lease_expired"
    assert await mark_processing(batch_job_id) is None


@pytest.mark.asyncio
async def test_expired_fail_policy_job_is_failed_not_replayed(batch_job_id: str) -> None:
    await create_job(
        batch_job_id,
        None,
        [{"force_rebuild": False}],
        JobMetadata(
            operation="system_kb_reindex",
            tenant_id=os.environ["TENANT"],
            config={"stale_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY},
        ),
    )
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    await _expire(batch_job_id)

    assert await recover_stale_batch_jobs(tenant_id=os.environ["TENANT"]) == 1
    row = await _job_row(batch_job_id)
    assert row["status"] == "failed"
    assert row["processed_items"] == 1
    assert row["abandonment_reason"] == "lease_expired"
    assert await mark_processing(batch_job_id) is None


@pytest.mark.asyncio
async def test_provider_results_require_submitted_authority(batch_job_id: str) -> None:
    await _create_job(batch_job_id, execution_mode="provider_batch")
    claim = await mark_processing(batch_job_id)
    assert claim is not None
    assert await mark_provider_batch_submitted(
        claim,
        {"provider": "openai", "provider_batch_id": "external-1"},
    )
    provider_claims = await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"])
    provider_ownership = next(
        provider_claim.ownership
        for provider_claim in provider_claims
        if provider_claim.ownership.job_id == batch_job_id
    )
    assert await complete_provider_batch_poll(
        provider_ownership,
        {"provider_status": "completed"},
        [{"index": 0, "success": True, "result": {"score": 0.8}, "error": None}],
    )
    assert (await _job_row(batch_job_id))["processed_items"] == 1

    with pytest.raises(BatchJobClaimLost):
        await complete_provider_batch_poll(
            provider_ownership,
            {"provider_status": "completed"},
            [{"index": 0, "success": True, "result": {"late": True}, "error": None}],
        )


@pytest.mark.parametrize("operation", ["tool_async", "sub_agent_async"])
@pytest.mark.parametrize("has_terminal_item", [False, True])
async def test_repeated_stale_recovery_has_a_finite_replay_budget_and_preserves_committed_result(
    batch_job_id: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    has_terminal_item: bool,
) -> None:
    monkeypatch.setattr("config.settings.ASYNC_STALE_RECOVERY_MAX_ATTEMPTS", 3)
    from framework.budget import tenant_budget_context
    from framework.execution.root_turn import hold_root_turn
    from framework.execution.runtime_context import RuntimeContext
    from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from framework.models.agent_models import AgentConfig
    from framework.services.conversation_root_turn_service import bind_root_turn
    from framework.services.conversation_service import ConversationService
    from framework.services.execution_contract import build_execution_part_id, build_execution_response_part_id
    from framework.services.execution_service import ExecutionService
    from framework.tools.runtime_context import ToolRuntimeSnapshot

    agent_id = f"recovery-{batch_job_id}"
    await (await get_database()).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    conversation = await ConversationService.create_conversation(
        owner_user_id=_TEST_USER_ID, agent_id=agent_id, title="Finite recovery"
    )
    conversation_id = conversation.id
    call_id, root_call_id = f"child-{batch_job_id}", f"root-{batch_job_id}"
    run = await ConversationService.create_run(
        conversation_id=conversation_id, root_call_id=root_call_id, user_id=_TEST_USER_ID
    )
    async with hold_root_turn(tenant_id=os.environ["TENANT"], conversation_id=conversation_id, run_id=run.id) as lease:
        with bind_root_turn(lease):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                tool_name="ResearchAgent",
                part_type="tool_request" if operation == "tool_async" else "sub_agent_request",
                input_data={"task": "recover"},
                parent_call_id=root_call_id,
                root_call_id=root_call_id,
                seq=await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1),
            )
    prefix = (
        job_store.TOOL_ASYNC_JOB_ID_PREFIX if operation == "tool_async" else job_store.SUB_AGENT_ASYNC_JOB_ID_PREFIX
    )
    batch_job_id = job_store.async_job_id(prefix, conversation_id, call_id)
    request_context = RuntimeContext(memory_enabled=True)
    runtime_config = (
        {"tool_runtime": ToolRuntimeSnapshot.from_request_context(request_context).to_payload()}
        if operation == "tool_async"
        else {"request_context": request_context.to_payload()}
    )
    await create_job(
        batch_job_id,
        _TEST_USER_ID,
        [{"value": "input"}],
        JobMetadata(
            operation=operation,
            tenant_id=os.environ["TENANT"],
            budget_context=tenant_budget_context(os.environ["TENANT"]).model_dump(mode="json", by_alias=True),
            model_policy_overlay=None,
            runtime_scope_snapshot=RuntimeScopeSnapshot(
                runtime_provider=None, runtime_scope_path=(), runtime_effective_config={}, runtime_context={}
            ),
            config={
                **runtime_config,
                "conversation_id": conversation_id,
                "tool_call_id": call_id,
                "tool_name": "ResearchAgent",
                "parent_call_id": root_call_id,
                "root_call_id": root_call_id,
            },
        ),
    )
    for attempt in range(3):
        ownership = await mark_processing(batch_job_id)
        assert ownership is not None
        if attempt == 2 and has_terminal_item:
            await save_results(ownership, [{"index": 0, "success": True, "result": "already committed", "error": None}])
        await _expire(batch_job_id)
        assert await recover_stale_async_jobs(tenant_id=os.environ["TENANT"]) == 1
        row = await _job_row(batch_job_id)
        if attempt < 2:
            assert row["status"] == "queued"
            assert row["failed_attempts"] == attempt + 1
        elif has_terminal_item:
            assert row["status"] == "completed"
            assert row["failed_attempts"] == 2
            assert row["processed_items"] == 1
        else:
            assert row["status"] == "failed"
            assert row["failed_attempts"] == 3
            assert row["processed_items"] == 0
            assert row["abandonment_reason"] == "stale_recovery_exhausted"
    assert await mark_processing(batch_job_id) is None
    assert await recover_stale_async_jobs(tenant_id=os.environ["TENANT"]) == 0

    request = await ConversationService.get_conversation_part(
        build_execution_part_id(conversation_id, call_id), conversation_id=conversation_id
    )
    assert request is not None
    assert request.status == ("completed" if has_terminal_item else "failed")
    response = await ConversationService.get_conversation_part(
        build_execution_response_part_id(request.id), conversation_id=conversation_id
    )
    assert response is not None
    assert response.status == request.status
    if not has_terminal_item:
        assert "automatic replay stopped" in str(response.error_info)


@pytest.mark.asyncio
async def test_stopped_dispatch_expires_only_its_exact_process_claim_and_preserves_result(batch_job_id: str):
    conversation_id, call_id = batch_job_id, f"stopped-{batch_job_id}"
    batch_job_id = job_store.async_job_id(job_store.TOOL_ASYNC_JOB_ID_PREFIX, conversation_id, call_id)
    await create_job(
        batch_job_id,
        _TEST_USER_ID,
        [{"value": "input"}],
        JobMetadata(
            operation="tool_async",
            tenant_id=os.environ["TENANT"],
            config={
                "conversation_id": conversation_id,
                "tool_call_id": call_id,
                "tool_name": "lookup",
            },
        ),
    )
    ownership = await mark_processing(batch_job_id)
    assert ownership is not None
    assert not await job_store.expire_stopped_dispatch_claim(
        job_id=batch_job_id, claim_generation=ownership.generation + 1
    )
    await save_results(ownership, [{"index": 0, "success": True, "result": "committed", "error": None}])
    assert await job_store.expire_stopped_dispatch_claim(job_id=batch_job_id, claim_generation=ownership.generation)
    assert await recover_stale_async_jobs(tenant_id=os.environ["TENANT"]) == 1
    row = await _job_row(batch_job_id)
    assert row["status"] == "completed"
    assert row["processed_items"] == 1
    assert not await job_store.expire_stopped_dispatch_claim(job_id=batch_job_id, claim_generation=ownership.generation)


@pytest.mark.asyncio
async def test_expired_corrupt_metadata_is_quarantined_without_replaying_or_rewriting_results(
    batch_job_id: str, processing_tenant: str
) -> None:
    import json

    payloads = [
        "legacy-not-an-object",
        [],
        {},
        {"operation": "tool_async", "config": [], "tenant_id": processing_tenant},
    ]
    claims = []
    before_items = {}
    db = await get_database()
    for index, metadata in enumerate(payloads):
        job_id = f"{batch_job_id}-corrupt-{index}"
        await _create_job(job_id)
        claim = await mark_processing(job_id)
        assert claim is not None
        claims.append(claim)
        await save_results(claim, [{"index": 0, "success": True, "result": {"committed": index}, "error": None}])
        await _expire(job_id)
        async with db.async_session_factory() as session:
            before_items[job_id] = await session.scalar(
                sa.text("SELECT to_jsonb(i) FROM batch_job_items i WHERE job_id=:job"), {"job": job_id}
            )
            await session.execute(
                sa.text("UPDATE batch_jobs SET metadata=CAST(:metadata AS JSONB) WHERE id=:job"),
                {"job": job_id, "metadata": json.dumps(metadata)},
            )
            await session.commit()

    live_id = f"{batch_job_id}-live-corrupt"
    await _create_job(live_id)
    assert await mark_processing(live_id) is not None
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET metadata='[]'::jsonb WHERE id=:job"), {"job": live_id})
        await session.commit()

    # The same bounded worker sweep handles legacy scalar JSON and incomplete
    # object contracts; a live claim is never quarantined by this observer.
    assert await recover_stale_async_jobs(tenant_id=processing_tenant, limit=2) == 2
    assert await recover_stale_async_jobs(tenant_id=processing_tenant, limit=2) == 2
    assert await recover_stale_async_jobs(tenant_id=processing_tenant, limit=2) == 0
    assert (await _job_row(live_id))["status"] == "processing"
    async with db.async_session_factory() as session:
        for claim in claims:
            row = (
                (await session.execute(sa.text("SELECT * FROM batch_jobs WHERE id=:job"), {"job": claim.job_id}))
                .mappings()
                .one()
            )
            assert row["status"] == "failed" and row["abandonment_reason"] == "invalid_metadata"
            assert row["claim_token"] is None and row["lease_expires_at"] is None
            assert row["claim_generation"] == claim.generation and row["failed_attempts"] == 0
            assert (
                await session.scalar(
                    sa.text("SELECT to_jsonb(i) FROM batch_job_items i WHERE job_id=:job"), {"job": claim.job_id}
                )
                == before_items[claim.job_id]
            )
    for claim in claims:
        assert not await mark_completed(claim)
