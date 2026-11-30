from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa

from framework.batch.job_store import (
    JobMetadata,
    create_job,
    fail_queued_job_if_generation,
    get_status,
    mark_processing,
    recover_stale_batch_jobs,
)
from framework.database.connection import get_database
from framework.workers.batch_capacity import BatchJobBackgroundCapacity
from framework.workers.batch_worker import BatchJobWorker
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def _claim_generation(job_id: str) -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        return int(
            await session.scalar(
                sa.text("SELECT claim_generation FROM batch_jobs WHERE id = :job_id"),
                {"job_id": job_id},
            )
        )


async def test_poison_job_is_failed_at_its_generation_and_the_queue_keeps_moving(processing_tenant: str) -> None:
    user_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('poison-user')}")
    poison_job_id = RealTestDataFactory.create_unique_id("poison-system-kb-reindex")
    valid_job_id = RealTestDataFactory.create_unique_id("valid-kb-ingest")
    db = await get_database()

    assert (
        await create_job(
            poison_job_id,
            user_id,
            [],
            JobMetadata(
                operation="system_kb_reindex",
                tenant_id=processing_tenant,
                config={"budget_context": {"payload": "copy"}},
                budget_context={"metadata": "owner"},
            ),
        )
        is None
    )
    assert (
        await create_job(
            valid_job_id, user_id, [], JobMetadata(operation="kb_ingest", tenant_id=processing_tenant, config={})
        )
        is None
    )

    stale_ownership = await mark_processing(poison_job_id)
    assert stale_ownership is not None
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE id = :job_id"),
            {"job_id": poison_job_id},
        )
        await session.commit()
    assert await recover_stale_batch_jobs(tenant_id=processing_tenant) == 1
    current_generation = await _claim_generation(poison_job_id)
    stale_generation = current_generation - 1
    assert stale_generation >= 0

    assert not await fail_queued_job_if_generation(
        job_id=poison_job_id, claim_generation=stale_generation, error="stale observer"
    )
    stale_attempt = await get_status(poison_job_id)
    assert stale_attempt is not None
    assert stale_attempt["status"] == "queued"
    assert stale_attempt["error"] is None

    worker = BatchJobWorker(tenant=processing_tenant, background_capacity=BatchJobBackgroundCapacity(1))
    process_kb_ingest_job = AsyncMock(return_value=None)
    with patch("framework.workers.batch_worker.process_kb_ingest_job", new=process_kb_ingest_job):
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())

    poison = await get_status(poison_job_id)
    assert poison is not None
    assert poison["status"] == "failed"
    assert poison["error"] == "Job config budget_context conflicts with job metadata"
    assert await _claim_generation(poison_job_id) == current_generation
    process_kb_ingest_job.assert_awaited_once_with(job_id=valid_job_id, request_payload={}, tenant_id=processing_tenant)


async def test_transient_preclaim_capacity_preserves_the_wake_and_retries_its_queued_generation(processing_tenant):
    from framework.batch.job_store import defer_queued_job_if_generation, mark_completed
    from framework.database.errors import DatabaseBusyError

    job_id = RealTestDataFactory.create_unique_id("capacity-wake")
    await create_job(
        job_id,
        canonical_test_user_id(RealTestDataFactory.create_unique_id("capacity-user")),
        [],
        JobMetadata(operation="child_message_wake", tenant_id=processing_tenant, config={}),
    )
    worker = BatchJobWorker(tenant=processing_tenant, background_capacity=BatchJobBackgroundCapacity(1))
    busy = AsyncMock(side_effect=DatabaseBusyError(scope="registry", retry_after_seconds=2))
    with patch("framework.workers.batch_worker.process_async_job", busy):
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())
    waiting = await get_status(job_id)
    assert waiting["status"] == "queued" and waiting["error"] is None
    assert await _claim_generation(job_id) == 0
    await worker.poll()
    assert busy.await_count == 1
    assert not await defer_queued_job_if_generation(job_id=job_id, claim_generation=1, delay_seconds=60)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("UPDATE batch_jobs SET run_after = NOW() WHERE id = :id"), {"id": job_id})

    async def finish(**kwargs):
        ownership = await mark_processing(kwargs["job_id"])
        assert ownership is not None
        assert await mark_completed(ownership)

    with patch("framework.workers.batch_worker.process_async_job", side_effect=finish):
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())
    completed = await get_status(job_id)
    assert completed["status"] == "completed"
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(sa.text("SELECT failed_attempts FROM batch_jobs WHERE id = :id"), {"id": job_id}) == 0
        )
    assert await _claim_generation(job_id) == 1
    assert not await defer_queued_job_if_generation(job_id=job_id, claim_generation=0, delay_seconds=60)
