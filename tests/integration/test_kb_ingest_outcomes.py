"""Empty or malformed extraction results must never authorize deleting a replacement target."""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_store import count_kb_ingest_outcomes, create_job
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.job_admission import JobMetadata

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.parametrize("indexed_files", [1, 128])
async def test_kb_ingest_outcomes_classify_durable_results_in_one_read(processing_tenant, indexed_files):
    job_id = f"kb-ingest-outcomes-{uuid.uuid4()}"
    other_job_id = f"kb-ingest-outcomes-{uuid.uuid4()}"
    results = [
        ("completed", {"status": "added", "chunk_count": 2}),
    ] * indexed_files + [
        ("completed", {"status": "updated", "chunk_count": 1}),
        ("completed", {"status": "skipped", "chunk_count": 3}),
        ("completed", {"status": "skipped_empty", "chunk_count": 0}),
        ("failed", None),
        ("pending", None),
        ("completed", {"status": "error", "chunk_count": 1}),
        ("completed", {"status": "added", "chunk_count": 0}),
        ("completed", {"status": "added", "chunk_count": "not-a-number"}),
        ("completed", {"status": "added", "chunk_count": "1"}),
        ("completed", {"status": "added", "chunk_count": 1.5}),
        ("completed", {"status": "skipped_empty", "chunk_count": 1}),
        ("completed", None),
    ]
    metadata = JobMetadata(operation="kb_ingest", config={})
    try:
        await create_job(job_id, "ingest-outcomes-owner", [{} for _ in results], metadata)
        await create_job(other_job_id, "ingest-outcomes-other", [{}], metadata)
        async with get_async_session() as session:
            await session.execute(
                sa.text(
                    "UPDATE batch_job_items SET status=:status, result=CAST(:result AS jsonb) "
                    "WHERE job_id=:job_id AND item_index=:index"
                ),
                [
                    {"job_id": job_id, "index": index, "status": status, "result": json.dumps(result)}
                    for index, (status, result) in enumerate(results)
                ]
                + [{"job_id": other_job_id, "index": 0, "status": "failed", "result": None}],
            )
            await session.commit()

        db = await get_database()
        statements = []

        def record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record_statement)
        try:
            outcomes = await count_kb_ingest_outcomes(job_id)
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record_statement)
        assert outcomes == {"failed_items": 1, "empty_items": 1, "indexed_items": indexed_files + 2}
        assert len(statements) == 1
        assert sum(outcomes.values()) < len(results)  # Invalid outcomes cannot authorize completion.
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM batch_jobs WHERE id = ANY(:ids)"), {"ids": [job_id, other_job_id]}
            )
            await session.commit()
