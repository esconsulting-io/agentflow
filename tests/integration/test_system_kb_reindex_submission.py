"""Recurring reindex submissions retain history and deduplicate active work."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_database
from framework.knowledge.system_kb_reindex_job import (
    SYSTEM_KB_REINDEX_IDEMPOTENCY_KEY,
    SYSTEM_KB_REINDEX_OPERATION,
    enqueue_system_kb_reindex,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("terminal_status", ["completed", "failed"])
async def test_reindex_can_repeat_after_legacy_and_new_terminal_jobs(
    processing_tenant: str, terminal_status: str
) -> None:
    tenant_id = processing_tenant
    legacy_id = f"system_kb_reindex_legacy_{uuid4().hex}"
    db = await get_database()
    assert db is not None
    await create_job(
        legacy_id,
        None,
        [{"force_rebuild": False}],
        JobMetadata(
            operation=SYSTEM_KB_REINDEX_OPERATION,
            tenant_id=tenant_id,
            idempotency_key=SYSTEM_KB_REINDEX_IDEMPOTENCY_KEY,
        ),
    )
    try:
        # Old workers' queued jobs remain eligible for deduplication.
        legacy_active = await enqueue_system_kb_reindex(tenant_id=tenant_id)
        assert legacy_active.job_id == legacy_id
        assert legacy_active.deduplicated is True
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET status = :status WHERE id = :id"),
                {"id": legacy_id, "status": terminal_status},
            )
            await session.commit()

        # Concurrent scheduler submissions must create exactly one new job.
        submissions = await asyncio.gather(*(enqueue_system_kb_reindex(tenant_id=tenant_id) for _ in range(4)))
        first_id = submissions[0].job_id
        assert first_id != legacy_id
        assert {submission.job_id for submission in submissions} == {first_id}
        assert sum(not submission.deduplicated for submission in submissions) == 1
        assert {submission.status for submission in submissions} == {"queued"}

        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET status = :status WHERE id = :id"),
                {"id": first_id, "status": terminal_status},
            )
            await session.commit()
        next_run = await enqueue_system_kb_reindex(tenant_id=tenant_id)
        assert next_run.deduplicated is False
        assert next_run.job_id not in {legacy_id, first_id}
        assert (await enqueue_system_kb_reindex(tenant_id=tenant_id)).job_id == next_run.job_id

        async with db.async_session_factory() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT id, status, metadata->>'idempotency_key' AS key "
                        "FROM batch_jobs WHERE metadata->>'tenant_id' = :tenant_id "
                        "AND metadata->>'operation' = :operation"
                    ),
                    {"tenant_id": tenant_id, "operation": SYSTEM_KB_REINDEX_OPERATION},
                )
            ).all()
        assert {row.id: row.status for row in rows} == {
            legacy_id: terminal_status,
            first_id: terminal_status,
            next_run.job_id: "queued",
        }
        assert len({row.key for row in rows}) == 3
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "DELETE FROM batch_jobs WHERE metadata->>'tenant_id' = :tenant_id "
                    "AND metadata->>'operation' = :operation"
                ),
                {"tenant_id": tenant_id, "operation": SYSTEM_KB_REINDEX_OPERATION},
            )
            await session.commit()
