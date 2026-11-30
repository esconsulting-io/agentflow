from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os

import pytest
import sqlalchemy as sa

from framework.batch.job_store import (
    JobMetadata,
    create_job,
    defer_processing_job,
    get_pending_jobs,
    get_status,
    mark_completed,
    mark_processing,
    recover_stale_batch_jobs,
)
from framework.database.connection import get_database
from framework.workers import batch_worker
from framework.workers.batch_capacity import BatchJobBackgroundCapacity
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


async def test_deferred_job_is_hidden_until_its_next_attempt() -> None:
    job_id = RealTestDataFactory.create_unique_id("deferred-job")
    tenant_id = RealTestDataFactory.create_unique_id("deferred-tenant")
    user_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('deferred-user')}")
    metadata = JobMetadata(operation="goal_check_now", tenant_id=tenant_id)
    db = await get_database()

    assert await create_job(job_id, user_id, [], metadata) is None
    try:
        ownership = await mark_processing(job_id)
        assert ownership is not None
        assert await defer_processing_job(ownership, "Another goal run is active.", delay_seconds=60) is True

        job = await get_status(job_id)
        assert job is not None
        assert job["status"] == "queued"
        assert job["error"] == "Another goal run is active."
        assert job_id not in {
            pending["id"] for pending in await get_pending_jobs(tenant_id=tenant_id, include_request_payload=False)
        }

        available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET run_after = :available_at
                    WHERE id = :job_id
                    """
                ),
                {"job_id": job_id, "available_at": available_at},
            )
            await session.commit()

        assert job_id in {
            pending["id"] for pending in await get_pending_jobs(tenant_id=tenant_id, include_request_payload=False)
        }
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            await session.commit()


async def test_stale_claim_cannot_defer_a_replacement_attempt() -> None:
    job_id = RealTestDataFactory.create_unique_id("stale-deferred-job")
    tenant_id = os.environ["TENANT"]
    user_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('stale-deferred-user')}")
    db = await get_database()

    assert await create_job(job_id, user_id, [], JobMetadata(operation="completion", tenant_id=tenant_id)) is None
    try:
        claim_a = await mark_processing(job_id)
        assert claim_a is not None
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE id = :job_id"),
                {"job_id": job_id},
            )
            await session.commit()

        assert await recover_stale_batch_jobs(tenant_id=tenant_id) == 1
        claim_b = await mark_processing(job_id)
        assert claim_b is not None
        assert not await defer_processing_job(claim_a, "stale", delay_seconds=60)
        assert await defer_processing_job(claim_b, "busy", delay_seconds=60)

        async with db.async_session_factory() as session:
            row = (
                (
                    await session.execute(
                        sa.text(
                            """
                        SELECT status, claim_token, claim_started_at, lease_expires_at, heartbeat_at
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
        assert dict(row) == {
            "status": "queued",
            "claim_token": None,
            "claim_started_at": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
        }
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            await session.commit()


async def test_interactive_wake_passes_full_bulk_page_and_next_slot_goes_to_oldest(processing_tenant, monkeypatch):
    worker = batch_worker.BatchJobWorker(processing_tenant, background_capacity=BatchJobBackgroundCapacity(1))
    owner = canonical_test_user_id("batch-poll-priority")
    started = []

    async def finish(*, job_id, **kwargs):
        claim = await mark_processing(job_id)
        assert claim and await mark_completed(claim)
        started.append(job_id)

    monkeypatch.setattr(batch_worker, "process_batch_job", finish)
    monkeypatch.setattr(batch_worker, "process_async_job", finish)
    for index in range(14):
        operation = "completion" if index < 12 else "goal_check_now"
        await create_job(f"dispatch-{index}", owner, [], JobMetadata(operation=operation, tenant_id=processing_tenant))

    for expected in (["dispatch-12"], ["dispatch-12", "dispatch-0"], ["dispatch-12", "dispatch-0", "dispatch-13"]):
        await worker.poll()
        await asyncio.gather(*worker._async_job_tasks.values())
        assert started == expected
