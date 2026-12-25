"""The slide queue must persist, deduplicate and complete deleted-source work."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.attachments.slide_deck_queue import OPERATION, enqueue_slide_deck
from agentflow_core.batch.job_store import get_status
from agentflow_core.database.connection import get_async_session
from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
from agentflow_core.workers.batch_worker import BatchJobWorker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_slide_job_is_durable_idempotent_and_deleted_source_does_not_resurrect(requires_database):
    file_id = str(uuid4())
    tenant = os.environ["TENANT"]
    job_id = f"{OPERATION}_{file_id}"
    try:
        await enqueue_slide_deck(file_id, tenant=tenant, user_id=None)
        await enqueue_slide_deck(file_id, tenant=tenant, user_id=None)
        before = await get_status(job_id)
        assert before["status"] == "queued"
        assert before["metadata"]["config"] == {"file_id": file_id}
        async with get_async_session() as session:
            count = await session.scalar(text("SELECT count(*) FROM batch_jobs WHERE id = :id"), {"id": job_id})
        assert count == 1
        worker = BatchJobWorker(tenant=tenant, background_capacity=BatchJobBackgroundCapacity(1))
        await worker._process_job(
            {
                "id": job_id,
                "claim_generation": 0,
                "created_by_user_id": None,
                "metadata": before["metadata"],
            }
        )
        await worker._async_job_tasks[job_id]
        after = await get_status(job_id)
        assert after["status"] == "completed"
        assert after["error"] is None
    finally:
        async with get_async_session() as session:
            await session.execute(text("DELETE FROM batch_jobs WHERE id = :id"), {"id": job_id})
            await session.commit()
