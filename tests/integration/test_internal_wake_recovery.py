"""Short-lease internal wakes use the same bounded crash recovery as their shared lifecycle."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch import async_job_recovery, job_store
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.job_control import job_recovery
from agentflow_core.job_admission import JobMetadata
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_short_lease_root_wakes_cannot_escape_the_failed_attempt_cap(processing_tenant, monkeypatch):
    monkeypatch.setattr("agentflow_core.config.settings.ASYNC_STALE_RECOVERY_MAX_ATTEMPTS", 3)
    operations = (
        "artifact_action_follow_up",
        "goal_progress_after_artifact_action",
        "question_answer_follow_up",
        "agent_lab_lane",
    )
    jobs = [f"wake-recovery-{uuid4()}" for _ in operations]
    for job_id, operation in zip(jobs, operations, strict=True):
        await job_store.create_job(
            job_id,
            canonical_test_user_id("wake-recovery-owner"),
            [],
            JobMetadata(operation=operation, config={}),
        )

    async def rows():
        async with get_async_session() as session:
            return (
                (
                    await session.execute(
                        sa.text(
                            "SELECT id,status,failed_attempts,error,abandonment_reason,started_at,lease_expires_at "
                            "FROM batch_jobs WHERE id=ANY(CAST(:ids AS varchar[])) ORDER BY id"
                        ),
                        {"ids": jobs},
                    )
                )
                .mappings()
                .all()
            )

    for attempt in range(1, 4):
        claims = [await job_store.mark_processing(job_id) for job_id in jobs]
        assert all(claim is not None for claim in claims)
        active = await rows()
        assert all(row["lease_expires_at"] - row["started_at"] == timedelta(seconds=90) for row in active)
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' "
                    "WHERE id=ANY(CAST(:ids AS varchar[]))"
                ),
                {"ids": jobs},
            )
        # The generic path neither requeues these wakes forever nor consumes the
        # row before the canonical async recovery can count its failed attempt.
        assert await job_store.recover_stale_batch_jobs() == 0
        assert await async_job_recovery.recover_stale_async_jobs(tenant_id=processing_tenant) == len(jobs)
        recovered = await rows()
        assert all(row["failed_attempts"] == attempt for row in recovered)
        if attempt < 3:
            assert all(row["status"] == "queued" and row["lease_expires_at"] is None for row in recovered)
        else:
            assert all(
                row["status"] == "failed"
                and row["abandonment_reason"] == "stale_recovery_exhausted"
                and row["error"] == job_recovery.STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR
                for row in recovered
            )
            assert [await job_store.mark_processing(job_id) for job_id in jobs] == [None] * len(jobs)
