"""Reindex resubmission uses retained originals and a real terminal PostgreSQL job.

The former fixture supplied an unpersisted mock KB without budget context. This
owns the KB/source rows and protects the observed per-KB idempotency collision.
The complete worker/rebuild suite supersedes this seam in the management slice.
"""

from uuid import UUID

import pytest
import sqlalchemy as sa

from framework.batch.job_store import mark_failed, mark_processing
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_async_session
from framework.knowledge import refresh
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceProcessingFailure,
    fail_source_processing,
    register_source_files_in_session,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def test_index_job_resubmission_survives_terminal_jobs(source_kb, processing_tenant) -> None:
    kb, _database = source_kb
    async with get_async_session() as session:
        versions = await register_source_files_in_session(
            session,
            kb_id=UUID(kb.id),
            sources=[
                SourceFileInput(
                    document_id="source-one",
                    object_key=f"knowledge_bases/{kb.id}/one.txt",
                    source_file="one.txt",
                    original_filename="one.txt",
                    media_type="text/plain",
                )
            ],
            state="queued",
        )
        await session.commit()
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[SourceProcessingFailure(**versions[0].model_dump(), error_message="Reader failed")],
    )

    async def submit():
        return await refresh.submit_reindex_job(
            kb=kb,
            user_id="integration-seams",
            tenant_id=processing_tenant,
            budget_context=tenant_budget_context(processing_tenant),
        )

    first = await submit()
    job_ids = [first.job_id]
    try:
        assert first.status == "queued"
        duplicate = await submit()
        assert duplicate.job_id == first.job_id
        ownership = await mark_processing(first.job_id)
        await mark_failed(ownership, "No provider work started")
        second = await submit()
        job_ids.append(second.job_id)
        assert second.job_id != first.job_id
        assert second.status == "queued"
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = ANY(:ids)"), {"ids": job_ids})
            await session.commit()
