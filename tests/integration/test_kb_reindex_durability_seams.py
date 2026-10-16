"""Reindex-submission seam test against real Postgres.

The batch-store idempotency unique index (``idx_batch_jobs_idempotency_key``)
is partial and can outlive terminal rows — a seam session-mocked unit tests
structurally cannot see, and one that shipped a live bug: every reindex
resubmission after a completed job 500ed with a UniqueViolation during the
2026-08 KB live campaign.

Requires a disposable tenant database:

    DATABASE_URL=postgresql://...  TENANT=<scratch_tenant> \
        uv run pytest tests/integration/test_kb_reindex_durability_seams.py
"""

from __future__ import annotations

import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa

from framework.budget import tenant_budget_context
from framework.database.connection import get_async_session, set_current_tenant
from framework.knowledge import refresh

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "")


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    yield
    set_current_tenant(None)


async def test_index_job_resubmission_survives_terminal_jobs() -> None:
    """A completed reindex job must not block the next one.

    The batch-store idempotency unique index covers terminal rows; this runs
    the submit path against it for real, so any durable per-KB key regression
    fails here with the UniqueViolation the live campaign hit."""
    kb = SimpleNamespace(id=str(uuid.uuid4()), source_type="file", source_paths=["knowledge_bases/x/a.txt"])
    first = await refresh.submit_reindex_job(
        kb=kb, user_id="integration-seams", tenant_id=TENANT, budget_context=tenant_budget_context(TENANT)
    )
    job_ids = [first.job_id]
    try:
        assert first.status == "queued"
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET status = 'completed' WHERE id = :id"),
                {"id": first.job_id},
            )
            await session.commit()

        second = await refresh.submit_reindex_job(
            kb=kb, user_id="integration-seams", tenant_id=TENANT, budget_context=tenant_budget_context(TENANT)
        )
        job_ids.append(second.job_id)
        assert second.job_id != first.job_id
        assert second.status == "queued"
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM batch_jobs WHERE id = ANY(:ids)"),
                {"ids": job_ids},
            )
            await session.commit()
