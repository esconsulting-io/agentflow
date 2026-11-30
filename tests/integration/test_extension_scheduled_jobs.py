from __future__ import annotations

from datetime import datetime, timezone
import os

import pytest
from sqlalchemy import text

from framework.bootstrap import tenant_bootstrap
from framework.database.connection import get_current_tenant, get_database, tenant_context

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_JOB_TYPE = "integration_extension_refresh"


@pytest.mark.asyncio
async def test_extension_scheduled_job_seed_is_set_based_idempotent_and_exact(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    specs = ({"job_type": _JOB_TYPE, "schedule": "0 6 * * *", "timezone": "UTC"},)
    next_run = datetime(2026, 8, 11, 6, tzinfo=timezone.utc)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.get_scheduled_job_specs", lambda _tenant: specs)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.calculate_next_run", lambda *_args: next_run)

    async with tenant_context(processing_tenant):
        database = await get_database()
        try:
            assert await tenant_bootstrap._seed_scheduled_jobs(database, get_current_tenant()) == 1
            assert await tenant_bootstrap._seed_scheduled_jobs(database, get_current_tenant()) == 0

            async with database.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "SELECT job_type, schedule, timezone, active, next_run_at "
                        "FROM scheduled_jobs WHERE tenant_id = :tenant_id AND job_type = :job_type"
                    ),
                    {"tenant_id": processing_tenant, "job_type": _JOB_TYPE},
                )
                row = result.mappings().one()

            assert dict(row) == {
                "job_type": _JOB_TYPE,
                "schedule": "0 6 * * *",
                "timezone": "UTC",
                "active": True,
                "next_run_at": next_run,
            }
        finally:
            async with database.async_session_factory() as session:
                await session.execute(
                    text("DELETE FROM scheduled_jobs WHERE tenant_id = :tenant_id AND job_type = :job_type"),
                    {"tenant_id": processing_tenant, "job_type": _JOB_TYPE},
                )
                await session.commit()
