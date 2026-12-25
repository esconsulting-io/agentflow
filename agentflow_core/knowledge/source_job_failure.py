"""Settle failed knowledge source jobs without loading job submission."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.knowledge.creation_publication import fail_created_knowledge_base_in_session, is_creation_job
from agentflow_core.security.redaction import redact_text


async def fail_source_job_in_session(session: AsyncSession, *, job_id: str, error_message: str) -> None:
    """Terminalize pending owned generations in the same transaction as job failure/cancellation.

    The caller holds the job row. Lock order remains job, KB, sources, matching
    publication. Published evidence and newer/removed generations are untouched.
    A failed creation job also keeps its knowledge base as a visible failed index.
    """
    job = (
        await session.execute(
            sa.text(
                "SELECT CAST(metadata->'config'->>'kb_id' AS uuid) AS kb_id, operation, "
                "metadata->'config' AS config FROM batch_jobs WHERE id=:job_id "
                "AND operation IN ('kb_ingest', 'kb_reindex', 'kb_refresh') "
                "AND status IN ('failed', 'cancelled')"
            ),
            {"job_id": job_id},
        )
    ).one_or_none()
    if job is None or job.kb_id is None:
        return
    creation = is_creation_job(job.config)
    if job.operation == "kb_refresh" and not creation:
        return
    kb_id = job.kb_id
    await session.execute(sa.text("SELECT id FROM knowledge_bases WHERE id=:id FOR UPDATE"), {"id": kb_id})
    if creation:
        await fail_created_knowledge_base_in_session(session, kb_id=str(kb_id), error=error_message)
    await session.execute(
        sa.text(
            """
            WITH requested AS (
                SELECT version->>'document_id' AS document_id, CAST(version->>'generation' AS uuid) AS generation
                FROM batch_jobs j CROSS JOIN LATERAL
                     jsonb_array_elements(j.metadata->'config'->'source_versions') AS version
                WHERE j.id=:job_id AND j.operation='kb_reindex'
                UNION ALL
                SELECT i.item_data->'source_version'->>'document_id',
                       CAST(i.item_data->'source_version'->>'generation' AS uuid)
                FROM batch_job_items i JOIN batch_jobs j ON j.id=i.job_id
                WHERE j.id=:job_id AND j.operation='kb_ingest'
            )
            UPDATE kb_source_files s SET state='failed', error_message=:error, updated_at=NOW()
            FROM requested r WHERE s.kb_id=:kb_id AND s.document_id=r.document_id
              AND s.generation=r.generation AND s.state IN ('queued', 'processing')
            """
        ),
        {"job_id": job_id, "kb_id": kb_id, "error": redact_text(error_message)[:1000]},
    )
