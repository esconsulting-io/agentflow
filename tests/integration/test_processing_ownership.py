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
    recover_stale_async_jobs,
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
            actor_principal_type="user",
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
            actor_principal_type="user",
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
            actor_principal_type="user",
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
            actor_principal_type="user",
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
