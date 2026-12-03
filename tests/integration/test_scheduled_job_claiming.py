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
async def test_reporting_worker_advances_coverage_without_claiming_or_reaping_other_jobs(
    processing_tenant, monkeypatch
):
    from framework.billing import usage_summary
    from scripts.run_reporting_worker import run

    class Clock(datetime):
        current = datetime(2026, 9, 10, 10, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current

    async def forbidden_handler(_tenant, _config):
        raise AssertionError("Reporting worker must not execute financial or paid maintenance jobs")

    monkeypatch.setattr(usage_summary, "datetime", Clock)
    monkeypatch.setattr(
        scheduled_job_worker,
        "_HANDLERS",
        {
            "sleep_time_memory_recovery": forbidden_handler,
            "funder_reservation_recovery": forbidden_handler,
        },
    )
    db = await get_database()
    job_types = ("usage_summary_daily", "sleep_time_memory_recovery", "funder_reservation_recovery")
    ids = {name: uuid4() for name in job_types}
    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    try:
        for name, job_id in ids.items():
            await _insert_job(db, job_id=job_id, tenant_id=processing_tenant, job_type=name, scheduled_run_at=due)
        async with db.async_session_factory() as session:
            for name, job_id in ids.items():
                await session.execute(
                    sa.text("""
                    INSERT INTO scheduled_job_executions(id, job_id, tenant_id, execution_key, status, started_at)
                    VALUES (:id, :job_id, :tenant, :key, 'running', now() - interval '2 hours')
                """),
                    {"id": uuid4(), "job_id": job_id, "tenant": processing_tenant, "key": "stale:" + name},
                )
            await session.commit()

        await run(processing_tenant, once=True)
        async with db.async_session_factory() as session:
            covered = await session.scalar(
                sa.text("SELECT covered_before FROM usage_summary_hour_state WHERE tenant_name=:tenant"),
                {"tenant": processing_tenant},
            )
            statuses = dict(
                (
                    await session.execute(
                        sa.text(
                            "SELECT execution_key, status FROM scheduled_job_executions "
                            "WHERE execution_key LIKE 'stale:%'"
                        )
                    )
                ).all()
            )
            assert covered == Clock.current.replace(minute=0)
            assert statuses == {
                "stale:usage_summary_daily": "failed",
                "stale:sleep_time_memory_recovery": "running",
                "stale:funder_reservation_recovery": "running",
            }
            # Move only this fixture's reporting occurrence due, simulating the next minute/hour.
            await session.execute(
                sa.text("UPDATE scheduled_jobs SET next_run_at=:due WHERE id=:id"),
                {"due": due + timedelta(seconds=1), "id": ids["usage_summary_daily"]},
            )
            await session.commit()
        Clock.current = datetime(2026, 9, 10, 11, 1, tzinfo=timezone.utc)
        await run(processing_tenant, once=True)
        async with db.async_session_factory() as session:
            assert await session.scalar(
                sa.text("SELECT covered_before FROM usage_summary_hour_state WHERE tenant_name=:tenant"),
                {"tenant": processing_tenant},
            ) == Clock.current.replace(minute=0)
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM scheduled_job_executions WHERE status='completed' AND job_id=:id"),
                    {"id": ids["usage_summary_daily"]},
                )
                == 2
            )
            untouched = (
                (
                    await session.execute(
                        sa.text("SELECT next_run_at FROM scheduled_jobs WHERE id = ANY(CAST(:ids AS uuid[]))"),
                        {"ids": [str(ids[name]) for name in job_types[1:]]},
                    )
                )
                .scalars()
                .all()
            )
            assert untouched == [due, due]
    finally:
        await _delete_jobs(db, *ids.values())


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


@pytest.mark.asyncio
async def test_each_lane_reaps_only_its_own_stale_executions(processing_tenant: str) -> None:
    """Fails when a lane marks another lane's stale execution failed (for example funder reaping general work)."""
    db = await get_database()
    job_types = ("sleep_time_memory_recovery", "funder_reservation_recovery")
    ids = {name: uuid4() for name in job_types}
    due = datetime.now(timezone.utc) + timedelta(hours=1)
    keys = {name: f"stale-lane:{uuid4()}:{name}" for name in job_types}
    try:
        for name, job_id in ids.items():
            await _insert_job(db, job_id=job_id, tenant_id=processing_tenant, job_type=name, scheduled_run_at=due)
        async with db.async_session_factory() as session:
            for name, job_id in ids.items():
                await session.execute(
                    sa.text("""
                    INSERT INTO scheduled_job_executions(id, job_id, tenant_id, execution_key, status, started_at)
                    VALUES (:id, :job_id, :tenant, :key, 'running', now() - interval '2 hours')
                """),
                    {"id": uuid4(), "job_id": job_id, "tenant": processing_tenant, "key": keys[name]},
                )
            await session.commit()

        async def statuses() -> dict[str, str]:
            async with db.async_session_factory() as session:
                rows = await session.execute(
                    sa.text(
                        "SELECT execution_key, status FROM scheduled_job_executions "
                        "WHERE execution_key = ANY(CAST(:keys AS text[]))"
                    ),
                    {"keys": list(keys.values())},
                )
                return {key.rsplit(":", 1)[1]: status for key, status in rows.all()}

        await scheduled_job_worker.reap_stale_executions(
            processing_tenant, lane=scheduled_job_worker.ScheduledJobLane.FUNDER_RECOVERY
        )
        assert await statuses() == {"sleep_time_memory_recovery": "running", "funder_reservation_recovery": "failed"}

        await scheduled_job_worker.reap_stale_executions(
            processing_tenant, lane=scheduled_job_worker.ScheduledJobLane.GENERAL
        )
        assert await statuses() == {"sleep_time_memory_recovery": "failed", "funder_reservation_recovery": "failed"}
    finally:
        await _delete_jobs(db, *ids.values())


@pytest.mark.asyncio
async def test_goal_reconciliation_is_seeded_claimed_once_and_records_failures(processing_tenant, monkeypatch):
    from unittest.mock import AsyncMock

    from framework.bootstrap.tenant_bootstrap import _seed_scheduled_jobs
    from framework.services import goal_continuation_reconciliation as reconciliation
    from framework.workers import scheduled_job_handlers

    monkeypatch.setattr(scheduled_job_worker, "_HANDLERS", {})
    scheduled_job_handlers.register_all_handlers()
    db = await get_database()
    await _seed_scheduled_jobs(db, processing_tenant)
    sweep = AsyncMock(
        side_effect=[
            reconciliation.GoalContinuationReconciliationResult(
                scanned=3, closed=1, reassessed=2, orphaned_waits=1, overdue_deadlines=1
            ),
            TypeError("invalid recovery payload"),
        ]
    )
    monkeypatch.setattr(reconciliation, "reconcile_stale_goal_continuations", sweep)
    job_id = None
    try:
        async with db.async_session_factory() as session:
            job_id = (
                await session.execute(
                    sa.text(
                        "UPDATE scheduled_jobs SET next_run_at = :due "
                        "WHERE tenant_id = :tenant AND job_type = 'goal_reconciliation' RETURNING id"
                    ),
                    {"due": datetime.now(timezone.utc) - timedelta(minutes=2), "tenant": processing_tenant},
                )
            ).scalar_one()
            await session.commit()

        await asyncio.gather(
            scheduled_job_worker.poll_tenant(processing_tenant),
            scheduled_job_worker.poll_tenant(processing_tenant),
        )
        sweep.assert_awaited_once_with()

        async with db.async_session_factory() as session:
            first = (
                (
                    await session.execute(
                        sa.text("SELECT status, result_json FROM scheduled_job_executions WHERE job_id = :id"),
                        {"id": job_id},
                    )
                )
                .mappings()
                .one()
            )
            assert first["status"] == "completed"
            assert first["result_json"] == {
                "scanned": 3,
                "closed": 1,
                "reassessed": 2,
                "orphaned_waits": 1,
                "overdue_deadlines": 1,
                "repaired_legacy_transitions": 0,
            }
            await session.execute(
                sa.text("UPDATE scheduled_jobs SET next_run_at = :due WHERE id = :id"),
                {"due": datetime.now(timezone.utc) - timedelta(minutes=1), "id": job_id},
            )
            await session.commit()

        await scheduled_job_worker.poll_tenant(processing_tenant)
        assert sweep.await_count == 2
        async with db.async_session_factory() as session:
            failed = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT status, error FROM scheduled_job_executions "
                            "WHERE job_id = :id AND status = 'failed'"
                        ),
                        {"id": job_id},
                    )
                )
                .mappings()
                .one()
            )
        assert failed["error"] == "invalid recovery payload"
    finally:
        if job_id is not None:
            await _delete_jobs(db, job_id)
