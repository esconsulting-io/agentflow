"""Atomic admission of work against retained knowledge-base source generations."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.job_store import BatchJobAlreadyExists, JobMetadata, create_job_in_session
from framework.budget.context import BudgetContext
from framework.database.connection import get_async_session, get_current_tenant
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.knowledge.creation_publication import fail_created_knowledge_base_in_session, is_creation_job
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceGenerationConflict,
    SourceIngestItem,
    SourceVersion,
    advance_source_generations_in_session,
    lock_kb_source_custody_in_session,
    register_source_files_in_session,
)
from framework.security.redaction import redact_text


@dataclass(frozen=True)
class SourceJobSubmission:
    job_id: str
    versions: tuple[SourceVersion, ...]


async def fail_source_job_in_session(session: AsyncSession, *, job_id: str, error_message: str) -> None:
    """Terminalize pending owned generations in the same transaction as job failure/cancellation.

    The caller holds the job row. Lock order remains job, KB, sources, matching
    publication. Published evidence and newer/removed generations are untouched.
    A failed creation job also keeps its knowledge base as a visible failed index.
    """
    job = (
        await session.execute(
            sa.text(
                "SELECT CAST(metadata->'config'->>'kb_id' AS uuid) AS kb_id, metadata->>'operation' AS operation, "
                "metadata->'config' AS config FROM batch_jobs WHERE id=:job_id "
                "AND metadata->>'operation' IN ('kb_ingest', 'kb_reindex', 'kb_refresh') "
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
                WHERE j.id=:job_id AND j.metadata->>'operation'='kb_reindex'
                UNION ALL
                SELECT i.item_data->'source_version'->>'document_id',
                       CAST(i.item_data->'source_version'->>'generation' AS uuid)
                FROM batch_job_items i JOIN batch_jobs j ON j.id=i.job_id
                WHERE j.id=:job_id AND j.metadata->>'operation'='kb_ingest'
            )
            UPDATE kb_source_files s SET state='failed', error_message=:error, updated_at=NOW()
            FROM requested r WHERE s.kb_id=:kb_id AND s.document_id=r.document_id
              AND s.generation=r.generation AND s.state IN ('queued', 'processing')
            """
        ),
        {"job_id": job_id, "kb_id": kb_id, "error": redact_text(error_message)[:1000]},
    )


async def admit_reindex_sources_in_session(
    session: AsyncSession,
    *,
    kb_id: UUID,
    denied_document_ids: tuple[str, ...],
    denied_file_names: tuple[str, ...],
) -> list[SourceVersion]:
    """Reserve the complete retained inventory in the caller's reindex job transaction."""
    await lock_kb_source_custody_in_session(session, kb_id=kb_id)
    rows = (
        (
            await session.execute(
                sa.text(
                    "SELECT document_id, generation, state, replaces_document_id FROM kb_source_files "
                    "WHERE kb_id=:kb_id AND state <> 'removed' ORDER BY document_id FOR UPDATE"
                ),
                {"kb_id": kb_id},
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        raise SourceGenerationConflict(
            "This knowledge base has no tracked files to rebuild. A knowledge base with files added before "
            "file tracking must be recreated to change its files."
        )
    if any(row["state"] in {"uploaded", "queued", "processing"} or row["replaces_document_id"] for row in rows):
        raise SourceGenerationConflict(
            "Files are already processing. Wait for them to finish and refresh the file list."
        )
    if await session.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id=:kb_id "
            "AND NOT EXISTS (SELECT 1 FROM kb_source_files s "
            "WHERE s.kb_id=d.kb_id AND s.document_id=d.document_id AND s.state <> 'removed'))"
        ),
        {"kb_id": kb_id},
    ):
        raise SourceGenerationConflict(
            "This knowledge base has files added before file tracking, so it cannot be rebuilt. "
            "Recreate the knowledge base to change its files."
        )
    return await advance_source_generations_in_session(
        session,
        kb_id=kb_id,
        versions=[SourceVersion(document_id=row["document_id"], generation=row["generation"]) for row in rows],
        denied_document_ids=denied_document_ids,
        denied_file_names=denied_file_names,
    )


async def _reject_other_pending_sources(session: AsyncSession, *, kb_id: UUID, versions: list[SourceVersion]) -> None:
    # Admission already holds the KB custody lock. A lost response or a second
    # browser must not start another operation while retained work is pending.
    if await session.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM kb_source_files WHERE kb_id=:kb_id "
            "AND state IN ('uploaded', 'queued', 'processing') "
            "AND NOT (document_id = ANY(CAST(:ids AS text[]))))"
        ),
        {"kb_id": kb_id, "ids": [version.document_id for version in versions]},
    ):
        raise SourceGenerationConflict(
            "Files are already processing. Wait for them to finish and refresh the file list."
        )


async def submit_uploaded_source_job(
    *,
    kb_id: UUID,
    sources: list[SourceFileInput],
    replacement: SourceVersion | None,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    denied_document_ids: tuple[str, ...],
    denied_file_names: tuple[str, ...],
) -> SourceJobSubmission:
    """Admit retained originals and their worker checkpoints in one transaction."""
    if tenant_id != get_current_tenant():
        raise ValueError("Source upload tenant differs from the active database tenant")
    job_id = str(uuid4())
    async with get_async_session() as session:
        versions = await register_source_files_in_session(
            session,
            kb_id=kb_id,
            sources=sources,
            state="queued",
            replacement=replacement,
            denied_document_ids=denied_document_ids,
            denied_file_names=denied_file_names,
        )
        await _reject_other_pending_sources(session, kb_id=kb_id, versions=versions)
        # A populated legacy index must be reconciled explicitly. Registering
        # only the new files would silently take custody of an incomplete KB.
        if await session.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id=:kb_id "
                "AND NOT EXISTS (SELECT 1 FROM kb_source_files s "
                "WHERE s.kb_id=d.kb_id AND s.document_id=d.document_id))"
            ),
            {"kb_id": kb_id},
        ):
            raise SourceGenerationConflict(
                "This knowledge base has files added before file tracking. "
                "Recreate the knowledge base to change its files."
            )
        existing = await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in versions],
            metadata=JobMetadata(
                operation="kb_ingest",
                config={"kb_id": str(kb_id)},
                tenant_id=tenant_id,
                budget_context=budget_context.model_dump(mode="json", by_alias=True),
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            ),
        )
        if existing is not None:
            raise BatchJobAlreadyExists("Source upload job identity is already in use")
        await session.commit()
    return SourceJobSubmission(job_id=job_id, versions=tuple(versions))


async def submit_failed_source_retry_job(
    *,
    kb_id: UUID,
    versions: list[SourceVersion],
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    denied_document_ids: tuple[str, ...],
    denied_file_names: tuple[str, ...],
) -> SourceJobSubmission:
    """Retry exactly failed, authorized originals without accepting new uploaded bytes.

    The generation change and its batch job commit together. A duplicate click
    carrying the old generation conflicts rather than dispatching a second job.
    """
    if tenant_id != get_current_tenant():
        raise ValueError("Source retry tenant differs from the active database tenant")
    if not 1 <= len(versions) <= 1000:
        raise ValueError("Source retry requires between 1 and 1000 sources")
    job_id = str(uuid4())
    async with get_async_session() as session:
        admitted = await advance_source_generations_in_session(
            session,
            kb_id=kb_id,
            versions=versions,
            failed_only=True,
            denied_document_ids=denied_document_ids,
            denied_file_names=denied_file_names,
        )
        await _reject_other_pending_sources(session, kb_id=kb_id, versions=admitted)
        existing = await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in admitted],
            metadata=JobMetadata(
                operation="kb_ingest",
                config={"kb_id": str(kb_id)},
                tenant_id=tenant_id,
                budget_context=budget_context.model_dump(mode="json", by_alias=True),
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            ),
        )
        if existing is not None:
            raise BatchJobAlreadyExists("Source retry job identity is already in use")
        await session.commit()
    return SourceJobSubmission(job_id=job_id, versions=tuple(admitted))
