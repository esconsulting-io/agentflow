"""Durable knowledge-base refresh jobs backed by the shared batch worker."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import copy
from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any
import uuid
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.job_store import (
    BatchJobAlreadyExists,
    create_job_in_session,
    get_status,
    mark_completed,
    mark_completed_in_session,
    mark_failed,
    mark_failed_in_session,
    parse_job_metadata,
    run_with_processing_lease,
    save_results,
    save_results_in_session,
)
from agentflow_core.batch.source_jobs import admit_reindex_sources_in_session
from agentflow_core.context.tool_context import set_tenant_context
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    set_current_tenant,
    tenant_write_scope,
)
from agentflow_core.database.job_control.job_claim import (
    BatchJobClaimLost,
    BatchJobOwnership,
    lock_processing_claim_in_session,
)
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.knowledge.creation_publication import is_creation_job, publish_created_knowledge_base_in_session
from agentflow_core.knowledge.kb_persistence import (
    REMOVED_CONFIG_KEY,
    ConfigPath,
    apply_config_changes,
    build_kb_cache_fingerprint,
    update_knowledge_base_row_in_session,
)
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.processing_status import (
    get_processing_status,
    with_processing_status,
    write_processing_status,
)
from agentflow_core.knowledge.source_files import (
    SourceFileRecord,
    SourceProcessingFailure,
    SourceVersion,
    begin_source_processing,
    fail_source_processing,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.security.redaction import redact_text
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.utils.db_session import write_scope

logger = get_logger()

KB_REFRESH_OPERATION = "kb_refresh"
KB_REINDEX_OPERATION = "kb_reindex"
REFRESH_FINALIZATION_KEY = "refresh_finalization"
SEARCHABLE_FINGERPRINT_KEY = "searchable_index_fingerprint"
SEARCHABLE_VERSION_KEY = "searchable_index_version"


@dataclass(frozen=True)
class RefreshJobSubmission:
    """Durable job identity returned by refresh and reindex submission."""

    job_id: str
    status: str


class IndexJobConflictError(Exception):
    """A different index-mutating job is already active for the knowledge base."""


def _canonical_uuid(value: str, *, field_name: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"Refresh job has an invalid {field_name}") from exc


def _website_status_changes(
    *,
    status: str,
    error: str | None = None,
    clear_refresh_flags: bool = False,
    require_refresh_on_failure: bool = False,
    finalization: dict[str, Any] | None = None,
    searchable_index: dict[str, Any] | None = None,
) -> dict[ConfigPath, object]:
    """Return the ``source_config`` paths a website refresh owns, set for this status."""
    website = ("website",)
    changes: dict[ConfigPath, object] = {
        ("processing_status",): get_processing_status({"processing_status": status}),
        (*website, "processing_error"): redact_text(error) if error else REMOVED_CONFIG_KEY,
    }
    if clear_refresh_flags:
        changes[(*website, "needs_refresh")] = REMOVED_CONFIG_KEY
        changes[(*website, "refresh_required_settings")] = REMOVED_CONFIG_KEY
        changes[("needs_reindex",)] = REMOVED_CONFIG_KEY
    elif require_refresh_on_failure:
        changes[(*website, "needs_refresh")] = True
    if finalization is not None:
        changes[(*website, REFRESH_FINALIZATION_KEY)] = copy.deepcopy(finalization)
    elif status == "ready":
        changes[(*website, REFRESH_FINALIZATION_KEY)] = REMOVED_CONFIG_KEY
    if searchable_index is not None:
        changes[(*website, SEARCHABLE_FINGERPRINT_KEY)] = searchable_index[SEARCHABLE_FINGERPRINT_KEY]
        changes[(*website, SEARCHABLE_VERSION_KEY)] = searchable_index[SEARCHABLE_VERSION_KEY]
    return changes


async def _write_website_status(
    session: AsyncSession,
    kb: KnowledgeBase,
    *,
    status: str,
    error: str | None = None,
    clear_refresh_flags: bool = False,
    require_refresh_on_failure: bool = False,
    finalization: dict[str, Any] | None = None,
    searchable_index: dict[str, Any] | None = None,
) -> dict[ConfigPath, object]:
    """Write the refresh's own status keys onto the current row in ``session`` and return the written changes.

    A refresh clears the refresh-required flags only while the row still carries the processing fingerprint it was
    loaded with. An edit to indexing or crawl settings during the crawl changes that fingerprint, so the flags it set
    stay: the published index was built from the settings the job loaded.
    """
    written_changes: dict[ConfigPath, object] = {}

    def changes(current: Mapping[str, Any]) -> dict[ConfigPath, object]:
        settings_unchanged = current.get("cache_fingerprint") == kb.persisted_cache_fingerprint
        written_changes.update(
            _website_status_changes(
                status=status,
                error=error,
                clear_refresh_flags=clear_refresh_flags and settings_unchanged,
                require_refresh_on_failure=require_refresh_on_failure,
                finalization=finalization,
                searchable_index=searchable_index,
            )
        )
        return {("source_config", *path): value for path, value in written_changes.items()}

    if await update_knowledge_base_row_in_session(session, kb.id, changes, expected_updated_at=None) is None:
        raise ValueError(f"Knowledge base '{kb.id}' was deleted during its refresh")
    return written_changes


async def _persist_website_status(
    kb: KnowledgeBase,
    *,
    status: str,
    error: str | None = None,
    clear_refresh_flags: bool = False,
    require_refresh_on_failure: bool = False,
    finalization: dict[str, Any] | None = None,
    searchable_index: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
) -> None:
    async with tenant_write_scope(session) as scoped:
        written_changes = await _write_website_status(
            scoped,
            kb,
            status=status,
            error=error,
            clear_refresh_flags=clear_refresh_flags,
            require_refresh_on_failure=require_refresh_on_failure,
            finalization=finalization,
            searchable_index=searchable_index,
        )
    kb.source_config = apply_config_changes(kb.source_config, written_changes)


def _refresh_finalization_marker(kb: KnowledgeBase) -> dict[str, Any] | None:
    website_config = (kb.source_config or {}).get("website") or {}
    marker = website_config.get(REFRESH_FINALIZATION_KEY)
    return marker if isinstance(marker, dict) else None


def _validated_finalization_marker(marker: dict[str, Any], *, job_id: str) -> dict[str, Any]:
    if marker.get("job_id") != job_id:
        raise ValueError("Refresh finalization marker belongs to a different job")
    fingerprint = marker.get(SEARCHABLE_FINGERPRINT_KEY)
    version = marker.get(SEARCHABLE_VERSION_KEY)
    documents_indexed = marker.get("documents_indexed")
    chunks_indexed = marker.get("chunks_indexed")
    if (
        not isinstance(fingerprint, str)
        or not fingerprint
        or isinstance(version, bool)
        or not isinstance(version, int)
        or version < 1
        or isinstance(documents_indexed, bool)
        or not isinstance(documents_indexed, int)
        or documents_indexed < 1
        or isinstance(chunks_indexed, bool)
        or not isinstance(chunks_indexed, int)
        or chunks_indexed < 1
    ):
        raise ValueError("Refresh finalization marker is invalid")
    return {
        "job_id": job_id,
        SEARCHABLE_FINGERPRINT_KEY: fingerprint,
        SEARCHABLE_VERSION_KEY: version,
        "documents_indexed": documents_indexed,
        "chunks_indexed": chunks_indexed,
    }


def _next_searchable_index_version(kb: KnowledgeBase) -> int:
    website_config = (kb.source_config or {}).get("website") or {}
    previous = website_config.get(SEARCHABLE_VERSION_KEY)
    if previous is None:
        return 1
    if isinstance(previous, bool) or not isinstance(previous, int) or previous < 0:
        raise ValueError("Knowledge base has an invalid searchable index version")
    return previous + 1


async def _active_index_job(
    session: Any,
    *,
    tenant_id: str,
    kb_id: str,
) -> tuple[str, str, str] | None:
    """Return the newest active index-mutating job for the KB, regardless of operation."""
    result = await session.execute(
        sa.text(
            """
            SELECT id, status, operation
            FROM batch_jobs
            WHERE operation IN (:refresh_operation, :reindex_operation)
              AND metadata->'config'->>'kb_id' = :kb_id
              AND status IN ('queued', 'processing')
            ORDER BY created_at DESC
            LIMIT 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "kb_id": kb_id,
            "refresh_operation": KB_REFRESH_OPERATION,
            "reindex_operation": KB_REINDEX_OPERATION,
        },
    )
    row = result.first()
    return (str(row.id), str(row.status), str(row.operation)) if row is not None else None


async def _submit_index_job(
    *,
    kb_id: str,
    operation: str,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    denied_document_ids: tuple[str, ...] = (),
    denied_file_names: tuple[str, ...] = (),
    session: AsyncSession | None = None,
) -> tuple[RefreshJobSubmission, bool]:
    """Create or deduplicate one durable index-mutating job; returns (submission, created).

    Refresh and reindex share a single per-KB submission advisory lock. Both
    operations rewrite the searchable index, so at most one of them may be
    active per knowledge base: a duplicate of the same operation dedups to the
    active job, while the other operation raises IndexJobConflictError instead
    of enqueueing a concurrent index mutation. The lock plus the active-job
    query own that serialization; the job carries no durable idempotency key,
    because the batch-store unique key index outlives terminal jobs and would
    otherwise reject every later reindex or refresh of the same KB.
    """
    lock_key = f"kb-refresh:{kb_id}"
    if tenant_id != get_current_tenant():
        raise ValueError("Index job tenant differs from the active database tenant")
    job_id = str(uuid.uuid4())
    metadata = JobMetadata(
        operation=operation,
        config={"kb_id": kb_id},
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )

    db = await get_database()
    async with write_scope(db, session) as scoped:
        await scoped.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )
        existing = await _active_index_job(
            scoped,
            tenant_id=tenant_id,
            kb_id=kb_id,
        )
        if existing is not None:
            existing_id, existing_status, existing_operation = existing
            if existing_operation != operation:
                raise IndexJobConflictError(
                    f"An active '{existing_operation}' job already owns this knowledge base's index; "
                    "wait for it to finish before submitting another index operation"
                )
            return RefreshJobSubmission(job_id=existing_id, status=existing_status), False

        if operation == KB_REINDEX_OPERATION:
            versions = await admit_reindex_sources_in_session(
                scoped,
                kb_id=UUID(kb_id),
                denied_document_ids=denied_document_ids,
                denied_file_names=denied_file_names,
            )
            metadata = replace(
                metadata,
                config={"kb_id": kb_id, "source_versions": [version.model_dump(mode="json") for version in versions]},
            )
        collision = await create_job_in_session(
            scoped,
            job_id=job_id,
            user_id=user_id,
            items=[{"kb_id": kb_id}],
            metadata=metadata,
        )
        if collision is not None:
            raise BatchJobAlreadyExists("Index job identity is already in use")
        await write_processing_status(scoped, kb_id, "queued")

    return RefreshJobSubmission(job_id=job_id, status="queued"), True


async def submit_refresh_job(
    *,
    kb: KnowledgeBase,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
) -> RefreshJobSubmission:
    """Create or deduplicate a durable refresh job for one authorized KB."""
    kb_id = _canonical_uuid(str(kb.id), field_name="knowledge-base ID")
    if kb.source_type != "website":
        raise ValueError("Durable refresh currently supports knowledge bases with website sources only")
    if not kb.source_paths:
        raise ValueError("Knowledge base has no website source URL configured")

    submission, _created = await _submit_index_job(
        kb_id=kb_id,
        operation=KB_REFRESH_OPERATION,
        user_id=user_id,
        tenant_id=tenant_id,
        budget_context=budget_context,
    )
    return submission


async def submit_reindex_job(
    *,
    kb: KnowledgeBase,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    denied_document_ids: tuple[str, ...] = (),
    denied_file_names: tuple[str, ...] = (),
) -> RefreshJobSubmission:
    """Create or deduplicate a durable reindex job for one file-based KB."""
    kb_id = _canonical_uuid(str(kb.id), field_name="knowledge-base ID")
    if kb.source_type in {"url", "website"}:
        raise ValueError(
            "Durable reindex supports file-based knowledge bases only; use the refresh endpoint for website sources"
        )

    submission, _created = await _submit_index_job(
        kb_id=kb_id,
        operation=KB_REINDEX_OPERATION,
        user_id=user_id,
        tenant_id=tenant_id,
        budget_context=budget_context,
        denied_document_ids=denied_document_ids,
        denied_file_names=denied_file_names,
    )
    return submission


async def _refresh_website(kb: KnowledgeBase, *, force_rebuild: bool) -> dict[str, int]:
    if not kb.source_paths:
        raise ValueError("Knowledge base has no website source URL configured")
    if not kb._initialized:
        await kb.initialize()

    indexed_document_ids = await kb.build_or_load(
        force_rebuild=force_rebuild, allow_partial_website_crawl=force_rebuild
    )
    if not indexed_document_ids:
        raise ValueError("Website recrawl produced no documents; existing index preserved")

    build_chunk_count = kb._last_build_chunk_count
    chunks_indexed = await kb.vector_db.document_count() if build_chunk_count is None else build_chunk_count
    if chunks_indexed <= 0:
        raise ValueError("Website recrawl produced no chunks; existing index preserved")
    return {"documents_indexed": len(indexed_document_ids), "chunks_indexed": chunks_indexed}


async def _prepare_refresh_finalization(
    kb: KnowledgeBase,
    *,
    job_id: str,
    result: dict[str, int],
) -> dict[str, Any]:
    """Persist a resumable marker after the atomic index has been validated."""
    fingerprint = build_kb_cache_fingerprint(kb)
    stored_fingerprints = await kb.vector_db.cache_fingerprints()
    if stored_fingerprints != {fingerprint}:
        raise ValueError("Published website index fingerprint does not match the active configuration")
    marker = {
        "job_id": job_id,
        "documents_indexed": result["documents_indexed"],
        "chunks_indexed": result["chunks_indexed"],
        SEARCHABLE_FINGERPRINT_KEY: fingerprint,
        SEARCHABLE_VERSION_KEY: _next_searchable_index_version(kb),
    }
    await _persist_website_status(kb, status="processing", finalization=marker)
    return marker


async def _complete_index_job(ownership: BatchJobOwnership, result: dict[str, Any]) -> None:
    """Record the operation's exact summary dict and terminalize the job."""
    job_id = ownership.job_id
    await save_results(
        ownership,
        [{"index": 0, "success": True, "result": result, "error": None}],
    )
    if await mark_completed(ownership):
        return
    job = await get_status(job_id)
    if not isinstance(job, dict) or job.get("status") != "completed":
        raise RuntimeError("Knowledge-base index job could not be marked completed")


async def _finalize_refresh_marker(
    kb: KnowledgeBase,
    *,
    ownership: BatchJobOwnership,
    marker: dict[str, Any],
    session: AsyncSession | None = None,
) -> None:
    validated = _validated_finalization_marker(marker, job_id=ownership.job_id)
    result = {"documents_indexed": validated["documents_indexed"], "chunks_indexed": validated["chunks_indexed"]}
    async with tenant_write_scope(session) as scoped:
        await save_results_in_session(
            scoped, ownership, [{"index": 0, "success": True, "result": result, "error": None}]
        )
        if not await mark_completed_in_session(scoped, ownership):
            raise BatchJobClaimLost(f"Batch job {ownership.job_id!r} lost its claim before refresh could finish")
        written_changes = await _write_website_status(
            scoped, kb, status="ready", clear_refresh_flags=True, searchable_index=validated
        )
    kb.source_config = apply_config_changes(kb.source_config, written_changes)


async def _publish_created_website(
    kb: KnowledgeBase,
    *,
    ownership: BatchJobOwnership,
    marker: dict[str, Any],
    session: AsyncSession | None = None,
) -> None:
    """Record the crawl result, complete the creation job and activate its KB in one transaction."""
    validated = _validated_finalization_marker(marker, job_id=ownership.job_id)
    source_config = apply_config_changes(
        kb.source_config,
        _website_status_changes(
            status="ready",
            clear_refresh_flags=True,
            searchable_index={
                SEARCHABLE_FINGERPRINT_KEY: validated[SEARCHABLE_FINGERPRINT_KEY],
                SEARCHABLE_VERSION_KEY: validated[SEARCHABLE_VERSION_KEY],
            },
        ),
    )
    result = {"documents_indexed": validated["documents_indexed"], "chunks_indexed": validated["chunks_indexed"]}
    async with tenant_write_scope(session) as scoped:
        await save_results_in_session(
            scoped, ownership, [{"index": 0, "success": True, "result": result, "error": None}]
        )
        if not await publish_created_knowledge_base_in_session(scoped, kb_id=kb.id, source_config=source_config):
            raise ValueError("Website crawl produced no searchable content")
        if not await mark_completed_in_session(scoped, ownership):
            raise BatchJobClaimLost(f"Batch job {ownership.job_id!r} lost its claim before creation could finish")
    kb.source_config = source_config


async def process_kb_refresh_job(
    *,
    ownership: BatchJobOwnership,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Run one durable refresh through the existing KB refresh owner."""
    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    job_id = ownership.job_id

    raw_kb_id = request_payload.get("kb_id")
    if not isinstance(raw_kb_id, str):
        await mark_failed(ownership, "Refresh job has an invalid knowledge-base ID")
        return
    try:
        kb_id = _canonical_uuid(raw_kb_id, field_name="knowledge-base ID")
    except ValueError as exc:
        await mark_failed(ownership, str(exc))
        return
    kb: KnowledgeBase | None = None
    had_existing_index = False
    index_built = False
    index_published = False
    finalization_marker: dict[str, Any] | None = None
    creation = is_creation_job(request_payload)
    finish = _publish_created_website if creation else _finalize_refresh_marker
    try:
        # A failed creation is kept as an empty index; refreshing it retries the crawl in place, and its first
        # published chunks make it active.
        kb = await KnowledgeBase.load_from_database(kb_id, include_empty=True, include_inactive=creation)
        if kb is None:
            raise ValueError(f"Knowledge base '{kb_id}' not found")
        if kb.source_type != "website":
            raise ValueError("Durable refresh currently supports knowledge bases with website sources only")

        pending_marker = _refresh_finalization_marker(kb)
        if pending_marker is not None and pending_marker.get("job_id") == job_id:
            await finish(kb, ownership=ownership, marker=pending_marker)
            logger.info("Recovered durable KB refresh finalization", data={"job_id": job_id, "kb_id": kb_id})
            return

        await kb.adopt_tenant_embedding_model()
        await kb.initialize()
        had_existing_index = (await kb.vector_db.document_count()) > 0
        await _persist_website_status(kb, status="processing")
        # A refresh is always a full recrawl; a cache-valid KB would otherwise
        # skip the website source and terminalize the refresh as empty.
        result = await _refresh_website(kb, force_rebuild=True)
        index_built = True
        finalization_marker = await _prepare_refresh_finalization(kb, job_id=job_id, result=result)
        index_published = True
        await finish(kb, ownership=ownership, marker=finalization_marker)
        logger.info("Completed durable KB refresh", data={"job_id": job_id, "kb_id": kb_id, **result})
    except Exception as exc:  # noqa: BLE001 - worker must terminalize every refresh failure.
        safe_error = redact_text(f"Knowledge-base refresh failed: {exc}")
        if finalization_marker is not None:
            logger.error(
                "KB refresh failed after the index was committed; leaving the job recoverable",
                event="knowledge_base_refresh_finalization_failed",
                data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
                exc_info=True,
            )
            # The atomic index is already validated and searchable. Keep the
            # marker for worker recovery, but do not block reads while the
            # durable job projection is retried.
            if kb is not None:
                with contextlib.suppress(Exception):
                    await _persist_website_status(
                        kb,
                        status="processing",
                        clear_refresh_flags=True,
                        finalization=finalization_marker,
                        searchable_index={
                            SEARCHABLE_FINGERPRINT_KEY: finalization_marker[SEARCHABLE_FINGERPRINT_KEY],
                            SEARCHABLE_VERSION_KEY: finalization_marker[SEARCHABLE_VERSION_KEY],
                        },
                    )
            return
        with contextlib.suppress(Exception):
            await mark_failed(ownership, safe_error)
        # A failed creation's KB projection is written with the job failure.
        if kb is not None and kb.source_type == "website" and not creation:
            try:
                await _persist_website_status(
                    kb,
                    status="failed",
                    error=safe_error,
                    clear_refresh_flags=False,
                    require_refresh_on_failure=(index_built and not index_published) or not had_existing_index,
                )
            except Exception as status_exc:  # noqa: BLE001 - preserve the durable job failure if projection fails.
                logger.error(
                    "Could not persist failed website refresh status",
                    event="knowledge_base_refresh_failure_projection_failed",
                    data={"job_id": job_id, "kb_id": kb_id, "error_type": type(status_exc).__name__},
                    exc_info=True,
                )
        logger.error(
            "KB refresh failed",
            event="knowledge_base_refresh_failed",
            data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
            exc_info=True,
        )


async def _reindex_files(
    kb: KnowledgeBase,
    *,
    records: list[SourceFileRecord],
    tenant_id: str,
    ownership: BatchJobOwnership,
    creation: bool,
) -> dict[str, int]:

    terminal = [record for record in records if record.state in {"indexed", "empty"}]
    if terminal:
        unfinished = [record for record in records if record.state not in {"indexed", "empty"}]
        if unfinished and not creation:
            raise SourceGenerationConflict("Reindex source snapshot was only partially published")
        # A creation snapshot publishes its readable files and fails the rest; a replay after that
        # publication re-records the failures it reclaimed instead of building again.
        await fail_source_processing(
            kb_id=UUID(kb.id),
            job_ownership=ownership,
            failures=[
                SourceProcessingFailure(
                    document_id=record.document_id,
                    generation=record.generation,
                    error_message="File processing could not finish. Retry processing.",
                )
                for record in unfinished
            ],
        )
        return {
            "documents_indexed": sum(record.state == "indexed" for record in records),
            "chunks_indexed": sum(record.chunk_count for record in records),
        }
    store = get_s3_service(tenant_id)
    managed_sources: dict[str, SourceFileRecord] = {}
    try:
        for record in records:
            local_path = await store.download_kb_file(record.object_key)
            if local_path is None:
                raise ValueError(f"Original file '{record.original_filename or record.source_file}' is unavailable")
            if local_path in managed_sources:
                raise ValueError("Stored originals must download to distinct staging files")
            managed_sources[local_path] = record
        document_ids = await kb.build_or_load(
            force_rebuild=True,
            managed_sources=managed_sources,
            job_ownership=ownership,
            initial_build=creation,
        )
        chunks_indexed = kb._last_build_chunk_count
        if chunks_indexed is None:
            raise RuntimeError("Reindex did not produce a publication outcome")
        return {"documents_indexed": len(document_ids), "chunks_indexed": chunks_indexed}
    finally:
        for local_path in managed_sources:
            Path(local_path).unlink(missing_ok=True)  # noqa: ASYNC240  # ASYNC-1[cancellation-cleanup]: unlink managed_sources in finally synchronously so a re-cancel cannot skip it


async def _publish_created_files(
    kb: KnowledgeBase,
    *,
    ownership: BatchJobOwnership,
    result: dict[str, int],
    session: AsyncSession | None = None,
) -> None:
    """Record the build result and terminalize the creation job and its KB in one transaction."""

    async with tenant_write_scope(session) as scoped:
        await save_results_in_session(
            scoped, ownership, [{"index": 0, "success": True, "result": result, "error": None}]
        )
        if await publish_created_knowledge_base_in_session(
            scoped, kb_id=kb.id, source_config=with_processing_status(kb.source_config, "ready")
        ):
            applied = await mark_completed_in_session(scoped, ownership)
        else:
            applied = await mark_failed_in_session(
                scoped,
                ownership,
                "No searchable text. Check file errors. For scans, use a searchable PDF or choose a vision model.",
            )
        if not applied:
            raise BatchJobClaimLost(f"Batch job {ownership.job_id!r} lost its claim before creation could finish")


async def process_kb_reindex_job(
    *,
    ownership: BatchJobOwnership,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Build retained originals, then publish the entire owned generation snapshot atomically.

    A creation job builds its inactive KB the same way, then activates it with the job's completion.
    """
    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    job_id = ownership.job_id
    versions: list[SourceVersion] = []
    kb_id: str | None = None
    owns_kb_status = False
    try:
        raw_kb_id = request_payload.get("kb_id")
        if not isinstance(raw_kb_id, str):
            raise ValueError("Reindex job has an invalid knowledge-base ID")
        kb_id = _canonical_uuid(raw_kb_id, field_name="knowledge-base ID")
        job = await get_status(job_id)
        metadata = parse_job_metadata(job) if job is not None else None
        config = metadata.get("config") if metadata is not None else None
        if (
            metadata is None
            or metadata.get("operation") != KB_REINDEX_OPERATION
            or not isinstance(config, dict)
            or config.get("kb_id") != kb_id
        ):
            raise ValueError("Reindex job does not own this knowledge base")
        snapshot = config.get("source_versions")
        if not isinstance(snapshot, list) or not snapshot:
            raise ValueError("Reindex job has no retained source snapshot; submit a new rebuild")
        versions = [SourceVersion.model_validate_json(json.dumps(version)) for version in snapshot]
        creation = is_creation_job(config)
        kb = await KnowledgeBase.load_from_database(kb_id, include_empty=True, include_inactive=creation)
        if kb is None:
            raise ValueError(f"Knowledge base '{kb_id}' not found")
        if kb.source_type in {"url", "website"}:
            raise ValueError("Durable reindex supports file-based knowledge bases only")
        owns_kb_status = True
        await _write_owned_reindex_status(ownership, kb_id, "processing")
        # A rebuild embeds with a model the tenant allows; the fingerprint it pins names that model.
        await kb.adopt_tenant_embedding_model()
        records = await begin_source_processing(
            kb_id=UUID(kb_id),
            versions=versions,
            processing_fingerprint=build_kb_cache_fingerprint(kb),
            job_ownership=ownership,
        )
        await kb.initialize()
        result = await run_with_processing_lease(
            _reindex_files(kb, records=records, tenant_id=tenant_id, ownership=ownership, creation=creation), ownership
        )
        if creation:
            await _publish_created_files(kb, ownership=ownership, result=result)
        else:
            await _complete_index_job(ownership, result)
        logger.info("Completed durable KB reindex", data={"job_id": job_id, "kb_id": kb_id, **result})
    except BatchJobClaimLost:
        raise
    except Exception as exc:  # noqa: BLE001 - worker must terminalize every reindex failure.
        safe_error = redact_text(f"Knowledge-base reindex failed: {exc}")
        if owns_kb_status and kb_id is not None:
            try:
                await _write_owned_reindex_status(ownership, kb_id, "failed")
            except BatchJobClaimLost:
                pass
            except Exception as status_exc:  # noqa: BLE001 - projection failure must not strand the durable job.
                logger.error(
                    "Could not persist failed KB reindex status",
                    event="knowledge_base_reindex_status_save_failed",
                    data={"job_id": job_id, "kb_id": kb_id, "error_type": type(status_exc).__name__},
                    exc_info=True,
                )
        await mark_failed(ownership, safe_error)
        logger.error(
            "KB reindex failed",
            event="knowledge_base_reindex_failed",
            data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
            exc_info=True,
        )


async def _write_owned_reindex_status(
    ownership: BatchJobOwnership, kb_id: str, status: str, *, session: AsyncSession | None = None
) -> None:
    db = await get_database()
    async with write_scope(db, session) as scoped:
        await lock_processing_claim_in_session(scoped, ownership)
        await write_processing_status(scoped, kb_id, status)


__all__ = [
    "KB_REFRESH_OPERATION",
    "KB_REINDEX_OPERATION",
    "IndexJobConflictError",
    "RefreshJobSubmission",
    "process_kb_refresh_job",
    "process_kb_reindex_job",
    "submit_refresh_job",
    "submit_reindex_job",
]
