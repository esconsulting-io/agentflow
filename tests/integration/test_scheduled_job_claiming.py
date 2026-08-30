"""PostgreSQL-backed scheduled-job claiming regressions.

Claiming is a tenant-scoped transaction: it persists one execution for a due
occurrence and advances that occurrence. These tests exercise the persisted
happy path, foreign-tenant filtering, concurrent duplicate suppression, and
the existing-execution idempotency path against migrated PostgreSQL. SQL
substring fakes cannot observe those database semantics.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.workers import scheduled_job_worker
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.fixture
def registered_job_type() -> str:
    job_type = RealTestDataFactory.create_unique_id("integration_claim")

    async def handler(_tenant_id: str, _config: dict[str, object]) -> None:
        return None

    scheduled_job_worker.register_job_handler(job_type, handler)
    try:
        yield job_type
    finally:
        scheduled_job_worker._HANDLERS.pop(job_type, None)


async def _insert_job(
    db,
    *,
    job_id: UUID,
    tenant_id: str,
    job_type: str,
    scheduled_run_at: datetime,
) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO scheduled_jobs
                    (id, tenant_id, job_type, schedule, timezone, config_json, active, next_run_at)
                VALUES
                    (:id, :tenant_id, :job_type, '* * * * *', 'UTC', CAST(:config_json AS jsonb), true, :next_run_at)
                """
            ),
            {
                "id": job_id,
                "tenant_id": tenant_id,
                "job_type": job_type,
                "config_json": json.dumps({"source": "integration"}),
                "next_run_at": scheduled_run_at,
            },
        )
        await session.commit()


async def _delete_jobs(db, *job_ids: UUID) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM scheduled_jobs WHERE id = ANY(CAST(:job_ids AS uuid[]))"),
            {"job_ids": [str(job_id) for job_id in job_ids]},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_claim_due_job_is_tenant_scoped_and_duplicate_safe(
    processing_tenant: str,
    registered_job_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_job_id = uuid4()
    foreign_job_id = uuid4()
    scheduled_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    next_run = scheduled_run_at + timedelta(minutes=5)
    db = await get_database()
    monkeypatch.setattr(scheduled_job_worker, "calculate_next_run", lambda _schedule, _tz: next_run)
    try:
        await _insert_job(
            db,
            job_id=own_job_id,
            tenant_id=processing_tenant,
            job_type=registered_job_type,
            scheduled_run_at=scheduled_run_at,
        )
        await _insert_job(
            db,
            job_id=foreign_job_id,
            tenant_id="another-tenant",
            job_type=registered_job_type,
            scheduled_run_at=scheduled_run_at,
        )

        first, second = await asyncio.gather(
            scheduled_job_worker._claim_due_jobs(processing_tenant),
            scheduled_job_worker._claim_due_jobs(processing_tenant),
        )
        claimed = [job for result in (first, second) for job in result]

        assert len(claimed) == 1
        assert claimed[0]["id"] == str(own_job_id)
        assert claimed[0]["scheduled_run_at"] == scheduled_run_at
        assert claimed[0]["execution_key"] == f"{own_job_id}:{scheduled_run_at.isoformat(timespec='seconds')}"

        async with db.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT id, tenant_id, next_run_at FROM scheduled_jobs WHERE id IN (:own_id, :foreign_id)"
                        ),
                        {"own_id": own_job_id, "foreign_id": foreign_job_id},
                    )
                )
                .mappings()
                .all()
            )
            executions = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT tenant_id, execution_key, status FROM scheduled_job_executions "
                            "WHERE job_id = :job_id"
                        ),
                        {"job_id": own_job_id},
                    )
                )
                .mappings()
                .all()
            )

        rows_by_id = {row["id"]: dict(row) for row in rows}
        assert rows_by_id == {
            foreign_job_id: {"id": foreign_job_id, "tenant_id": "another-tenant", "next_run_at": scheduled_run_at},
            own_job_id: {"id": own_job_id, "tenant_id": processing_tenant, "next_run_at": next_run},
        }
        assert [dict(row) for row in executions] == [
            {
                "tenant_id": processing_tenant,
                "execution_key": f"{own_job_id}:{scheduled_run_at.isoformat(timespec='seconds')}",
                "status": "queued",
            }
        ]
    finally:
        await _delete_jobs(db, own_job_id, foreign_job_id)


@pytest.mark.asyncio
async def test_claim_due_job_does_not_duplicate_an_existing_execution(
    processing_tenant: str,
    registered_job_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    execution_id = uuid4()
    scheduled_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    next_run = scheduled_run_at + timedelta(minutes=5)
    execution_key = f"{job_id}:{scheduled_run_at.isoformat(timespec='seconds')}"
    db = await get_database()
    monkeypatch.setattr(scheduled_job_worker, "calculate_next_run", lambda _schedule, _tz: next_run)
    try:
        await _insert_job(
            db,
            job_id=job_id,
            tenant_id=processing_tenant,
            job_type=registered_job_type,
            scheduled_run_at=scheduled_run_at,
        )
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO scheduled_job_executions
                        (id, job_id, tenant_id, execution_key, status, started_at)
                    VALUES
                        (:id, :job_id, :tenant_id, :execution_key, 'queued', now())
                    """
                ),
                {
                    "id": execution_id,
                    "job_id": job_id,
                    "tenant_id": processing_tenant,
                    "execution_key": execution_key,
                },
            )
            await session.commit()

        assert await scheduled_job_worker._claim_due_jobs(processing_tenant) == []

        async with db.async_session_factory() as session:
            job = (
                (
                    await session.execute(
                        sa.text("SELECT next_run_at FROM scheduled_jobs WHERE id = :id"),
                        {"id": job_id},
                    )
                )
                .mappings()
                .one()
            )
            execution_count = await session.scalar(
                sa.text("SELECT count(*) FROM scheduled_job_executions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )

        assert job["next_run_at"] == next_run
        assert execution_count == 1
    finally:
        await _delete_jobs(db, job_id)
