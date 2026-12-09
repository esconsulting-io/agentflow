"""The scheduled-job execution reaper's real SQL against a migrated database.

The unit test runs the handler on a fake session, so it cannot see a column the migrations dropped. This one does:
#3178 dropped ``scheduled_job_executions.tenant_id`` while the reaper still filtered on it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.workers import scheduled_job_handlers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


async def test_execution_reaper_deletes_only_finished_rows_past_the_window() -> None:
    db = await get_database()
    job_id = uuid4()
    old_id, recent_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO scheduled_jobs (id, tenant_id, job_type, schedule) "
                "VALUES (:id, current_database(), :job_type, '0 * * * *')"
            ),
            {"id": job_id, "job_type": f"reaper-{job_id}"},
        )
        await session.execute(
            sa.text(
                "INSERT INTO scheduled_job_executions (id, job_id, execution_key, status, started_at, completed_at) "
                "VALUES (:id, :job_id, :key, 'completed', :at, :at)"
            ),
            [
                {"id": old_id, "job_id": job_id, "key": f"old-{old_id}", "at": now - timedelta(days=30)},
                {"id": recent_id, "job_id": job_id, "key": f"recent-{recent_id}", "at": now - timedelta(minutes=5)},
            ],
        )

    try:
        result = await scheduled_job_handlers.handle_scheduled_job_execution_reaper(
            "integration-tenant", {"retention_days": 7}
        )

        assert result["deleted_executions"] >= 1
        async with db.async_session_factory() as session:
            remaining = set(
                (
                    await session.scalars(
                        sa.text("SELECT id FROM scheduled_job_executions WHERE job_id = :job_id"), {"job_id": job_id}
                    )
                ).all()
            )
        assert remaining == {recent_id}
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.text("DELETE FROM scheduled_jobs WHERE id = :id"), {"id": job_id})
