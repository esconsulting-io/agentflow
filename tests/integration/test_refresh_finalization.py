from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from framework.batch import job_store
from framework.database.connection import get_async_session
from framework.knowledge import refresh
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def finalizing_refresh(source_kb, processing_tenant):
    kb, _ = source_kb
    job_id = str(uuid4())
    await job_store.create_job(
        job_id,
        canonical_test_user_id("refresh-owner"),
        [{"kb_id": kb.id}],
        job_store.JobMetadata(operation="kb_refresh", tenant_id=processing_tenant, config={"kb_id": kb.id}),
    )
    ownership = await job_store.mark_processing(job_id)
    assert ownership is not None
    marker = {
        "job_id": job_id,
        "documents_indexed": 2,
        "chunks_indexed": 3,
        refresh.SEARCHABLE_FINGERPRINT_KEY: "published-index",
        refresh.SEARCHABLE_VERSION_KEY: 1,
    }
    await refresh._persist_website_status(kb, status="processing", finalization=marker)
    try:
        yield kb, ownership, marker
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = :id"), {"id": job_id})
            await session.commit()


async def persisted_refresh_state(kb_id, job_id):
    async with get_async_session() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT j.status, k.config->'source_config' AS source_config, "
                    "(SELECT count(*) FROM batch_job_items i WHERE i.job_id = j.id AND i.status = 'completed') "
                    "AS results FROM batch_jobs j CROSS JOIN knowledge_bases k WHERE j.id = :job AND k.id = :kb"
                ),
                {"job": job_id, "kb": UUID(kb_id)},
            )
        ).one()
    return row.status, row.source_config, row.results


async def test_failed_refresh_projection_keeps_the_job_retryable(finalizing_refresh):
    kb, ownership, marker = finalizing_refresh
    constraint = f"refresh_failure_{uuid4().hex}"
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                f"ALTER TABLE knowledge_bases ADD CONSTRAINT {constraint} "
                f"CHECK (id <> '{UUID(kb.id)}' OR config->'source_config'->>'processing_status' <> 'ready')"
            )
        )
        await session.commit()
    try:
        with pytest.raises(DBAPIError, match=constraint):
            await refresh._finalize_refresh_marker(kb, ownership=ownership, marker=marker)
        status, config, results = await persisted_refresh_state(kb.id, ownership.job_id)
        assert (status, config["processing_status"], results) == ("processing", "processing", 0)
        assert config["website"][refresh.REFRESH_FINALIZATION_KEY] == marker
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text(f"ALTER TABLE knowledge_bases DROP CONSTRAINT {constraint}"))
            await session.commit()

    await refresh._finalize_refresh_marker(kb, ownership=ownership, marker=marker)
    status, config, results = await persisted_refresh_state(kb.id, ownership.job_id)
    assert (status, config["processing_status"], results) == ("completed", "ready", 1)
    assert refresh.REFRESH_FINALIZATION_KEY not in config["website"]
    assert config["website"][refresh.SEARCHABLE_FINGERPRINT_KEY] == "published-index"
