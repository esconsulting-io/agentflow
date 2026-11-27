"""Revision 0377 terminates pending ``goal_turn_review`` jobs and leaves every other job alone, over a real tenant."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_JOBS = {
    "review-queued": ("goal_turn_review", "queued"),
    "review-processing": ("goal_turn_review", "processing"),
    "review-completed": ("goal_turn_review", "completed"),
    "timer-queued": ("goal_timer", "queued"),
}


@pytest.mark.asyncio
async def test_pending_goal_turn_reviews_fail_and_other_jobs_keep_their_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a queued or processing goal review is left for a worker that no longer handles it, or when the
    upgrade changes a finished review or a job of another operation."""
    migration = importlib.import_module("migrations.versions.0377_fail_goal_turn_review_jobs")
    async with disposable_guardrail_tenant("fail-goal-turn-review") as (_tenant, db):
        async with db.async_session_factory() as session:
            for job_id, (operation, status) in _JOBS.items():
                # A processing row carries a live claim (ck_batch_jobs_processing_claim_complete).
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO batch_jobs (
                            id, status, metadata, claim_token, claim_started_at, claim_owner_id,
                            lease_expires_at, heartbeat_at
                        ) VALUES (
                            :id, CAST(:status AS text), CAST(:metadata AS jsonb),
                            CASE WHEN CAST(:status AS text) = 'processing' THEN gen_random_uuid() END,
                            CASE WHEN CAST(:status AS text) = 'processing' THEN now() END,
                            CASE WHEN CAST(:status AS text) = 'processing' THEN 'worker-1' END,
                            CASE WHEN CAST(:status AS text) = 'processing' THEN now() + INTERVAL '15 minutes' END,
                            CASE WHEN CAST(:status AS text) = 'processing' THEN now() END
                        )
                        """
                    ),
                    {"id": job_id, "status": status, "metadata": json.dumps({"operation": operation})},
                )
            await session.commit()

        engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                migration.upgrade()
        finally:
            engine.dispose()

        async with db.async_session_factory() as session:
            rows = (
                await session.execute(
                    sa.text("SELECT id, status, error, completed_at FROM batch_jobs WHERE id = ANY(:ids)"),
                    {"ids": list(_JOBS)},
                )
            ).mappings()
            jobs = {row["id"]: row for row in rows}

        for job_id in ("review-queued", "review-processing"):
            assert jobs[job_id]["status"] == "failed"
            assert jobs[job_id]["error"] == "Goal turn review was removed."
            assert jobs[job_id]["completed_at"] is not None
        assert jobs["review-completed"]["status"] == "completed"
        assert jobs["timer-queued"]["status"] == "queued"
        assert jobs["timer-queued"]["error"] is None
