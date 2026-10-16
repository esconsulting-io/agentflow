"""Durable knowledge-base refresh jobs backed by the shared batch worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import contextlib
import copy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
import uuid
from uuid import UUID

import sqlalchemy as sa

from framework.batch.job_store import (
    BatchJobOwnership,
    JobMetadata,
    create_job_in_session,
    get_status,
    mark_completed,
    mark_failed,
    save_results,
)
from framework.budget.context import BudgetContext
from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_database, set_current_tenant
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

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


def _source_config_with_status(
    kb: KnowledgeBase,
    *,
    status: str,
    error: str | None = None,
    clear_refresh_flags: bool = False,
    require_refresh_on_failure: bool = False,
    finalization: dict[str, Any] | None = None,
    searchable_index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source_config = copy.deepcopy(kb.source_config or {})
    website_config = dict(source_config.get("website") or {})
    website_config["processing_status"] = status
    if error:
        website_config["processing_error"] = redact_text(error)
    else:
        website_config.pop("processing_error", None)
    if clear_refresh_flags:
        website_config.pop("needs_refresh", None)
        website_config.pop("refresh_required_settings", None)
        source_config.pop("needs_reindex", None)
    elif require_refresh_on_failure:
        website_config["needs_refresh"] = True
    if finalization is not None:
        website_config[REFRESH_FINALIZATION_KEY] = copy.deepcopy(finalization)
    elif status == "completed":
        website_config.pop(REFRESH_FINALIZATION_KEY, None)
    if searchable_index is not None:
        website_config[SEARCHABLE_FINGERPRINT_KEY] = searchable_index[SEARCHABLE_FINGERPRINT_KEY]
        website_config[SEARCHABLE_VERSION_KEY] = searchable_index[SEARCHABLE_VERSION_KEY]
    source_config["website"] = website_config
    return source_config


async def _persist_website_status(
    kb: KnowledgeBase,
    *,
    status: str,
    error: str | None = None,
    clear_refresh_flags: bool = False,
    require_refresh_on_failure: bool = False,
    finalization: dict[str, Any] | None = None,
    searchable_index: dict[str, Any] | None = None,
) -> None:
    previous = kb.source_config
    kb.source_config = _source_config_with_status(
        kb,
        status=status,
        error=error,
        clear_refresh_flags=clear_refresh_flags,
        require_refresh_on_failure=require_refresh_on_failure,
        finalization=finalization,
        searchable_index=searchable_index,
    )
    try:
        await kb.save_to_database()
    except Exception:
        kb.source_config = previous
        raise


async def _persist_queued_website_status(kb: KnowledgeBase) -> None:
    """Persist the queued projection without making queueing depend on a worker."""
    await _persist_website_status(kb, status="queued")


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
            SELECT id, status, metadata->>'operation' AS operation
            FROM batch_jobs
            WHERE metadata->>'tenant_id' = :tenant_id
              AND metadata->>'operation' IN (:refresh_operation, :reindex_operation)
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
    job_id = str(uuid.uuid4())
    metadata = JobMetadata(
        operation=operation,
        config={"kb_id": kb_id},
        tenant_id=tenant_id,
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )
        existing = await _active_index_job(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
        )
        if existing is not None:
            existing_id, existing_status, existing_operation = existing
            await session.commit()
            if existing_operation != operation:
                raise IndexJobConflictError(
                    f"An active '{existing_operation}' job already owns this knowledge base's index; "
                    "wait for it to finish before submitting another index operation"
                )
            return RefreshJobSubmission(job_id=existing_id, status=existing_status), False

        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[{"kb_id": kb_id}],
            metadata=metadata,
        )
        await session.commit()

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

    submission, created = await _submit_index_job(
        kb_id=kb_id,
        operation=KB_REFRESH_OPERATION,
        user_id=user_id,
        tenant_id=tenant_id,
        budget_context=budget_context,
    )
    if not created:
        return submission

    try:
        await _persist_queued_website_status(kb)
    except Exception as exc:  # noqa: BLE001 - queue durability must not be rolled back by status projection.
        logger.warning(
            "Queued KB refresh but could not persist the website status projection",
            event="knowledge_base_refresh_queue_projection_failed",
            data={"job_id": submission.job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
        )
    return submission


async def submit_reindex_job(
    *,
    kb: KnowledgeBase,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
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
    )
    return submission


async def _refresh_website(kb: KnowledgeBase, *, force_rebuild: bool) -> dict[str, int]:
    if not kb.source_paths:
        raise ValueError("Knowledge base has no website source URL configured")
    if not kb._initialized:
        await kb.initialize(load_source=False)

    indexed_document_ids = await kb.build_or_load(force_rebuild=force_rebuild)
    crawl_errors = list(getattr(getattr(kb, "_source", None), "crawl_errors", []) or [])
    if crawl_errors:
        raise ValueError(f"Website recrawl encountered {len(crawl_errors)} errors; existing index preserved")
    if not indexed_document_ids:
        raise ValueError("Website recrawl produced no documents; existing index preserved")

    build_chunk_count = getattr(kb, "_last_build_chunk_count", None)
    # Test doubles and older custom vector owners do not expose the count
    # captured by the atomic build owner; retain their established count path
    # while the production owner avoids a post-publish query.
    chunks_indexed = int(await kb.vector_db.document_count()) if build_chunk_count is None else int(build_chunk_count)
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
    fingerprints = getattr(kb.vector_db, "cache_fingerprints", None)
    if not callable(fingerprints):
        raise ValueError("Published website index cannot be validated")
    stored_fingerprints = await cast(Callable[[], Awaitable[set[str]]], fingerprints)()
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


async def _persist_completed_refresh_projection(kb: KnowledgeBase, marker: dict[str, Any]) -> None:
    await _persist_website_status(
        kb,
        status="completed",
        clear_refresh_flags=True,
        searchable_index={
            SEARCHABLE_FINGERPRINT_KEY: marker[SEARCHABLE_FINGERPRINT_KEY],
            SEARCHABLE_VERSION_KEY: marker[SEARCHABLE_VERSION_KEY],
        },
    )


async def _finalize_refresh_marker(
    kb: KnowledgeBase,
    *,
    ownership: BatchJobOwnership,
    marker: dict[str, Any],
) -> None:
    job_id = ownership.job_id
    validated = _validated_finalization_marker(marker, job_id=job_id)
    # Record only the refresh counters; the marker's fingerprint/version keys
    # are index-projection state, not job results.
    await _complete_index_job(
        ownership,
        {
            "documents_indexed": validated["documents_indexed"],
            "chunks_indexed": validated["chunks_indexed"],
        },
    )
    await _persist_completed_refresh_projection(kb, validated)


async def reconcile_refresh_finalization(
    kb: KnowledgeBase,
    *,
    job_id: str,
    job_status: str,
) -> bool:
    """Finish a published refresh when a worker died during finalization."""
    marker = _refresh_finalization_marker(kb)
    if marker is None or marker.get("job_id") != job_id or job_status != "completed":
        return False
    validated = _validated_finalization_marker(marker, job_id=job_id)
    await _persist_completed_refresh_projection(kb, validated)
    return True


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
    try:
        kb = await KnowledgeBase.load_from_database(kb_id)
        if kb is None:
            raise ValueError(f"Knowledge base '{kb_id}' not found")
        if kb.source_type != "website":
            raise ValueError("Durable refresh currently supports knowledge bases with website sources only")

        pending_marker = _refresh_finalization_marker(kb)
        if pending_marker is not None and pending_marker.get("job_id") == job_id:
            await _finalize_refresh_marker(kb, ownership=ownership, marker=pending_marker)
            logger.info("Recovered durable KB refresh finalization", data={"job_id": job_id, "kb_id": kb_id})
            return

        await kb.initialize(load_source=False)
        had_existing_index = (await kb.vector_db.document_count()) > 0
        await _persist_website_status(kb, status="processing")
        # A refresh is always a full recrawl; a cache-valid KB would otherwise
        # skip the website source and terminalize the refresh as empty.
        result = await _refresh_website(kb, force_rebuild=True)
        index_built = True
        finalization_marker = await _prepare_refresh_finalization(kb, job_id=job_id, result=result)
        index_published = True
        await _finalize_refresh_marker(kb, ownership=ownership, marker=finalization_marker)
        logger.info("Completed durable KB refresh", data={"job_id": job_id, "kb_id": kb_id, **result})
    except Exception as exc:  # noqa: BLE001 - worker must terminalize every refresh failure.
        safe_error = redact_text(f"Knowledge-base refresh failed: {exc}")
        if finalization_marker is not None:
            logger.error(
                "KB refresh failed after the index was committed; leaving the job recoverable",
                event="knowledge_base_refresh_finalization_failed",
                data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
            )
            # The atomic index is already validated and searchable. Keep the
            # marker for worker recovery, but do not block reads while the
            # durable job projection is retried.
            if kb is not None:
                with contextlib.suppress(Exception):
                    await _persist_website_status(
                        kb,
                        status="completed",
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
        if kb is not None and kb.source_type == "website":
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
                )
        logger.error(
            "KB refresh failed",
            event="knowledge_base_refresh_failed",
            data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
        )


async def _clear_reindex_flag(kb_id: str, *, expected_updated_at: datetime) -> None:
    """Remove only the ``needs_reindex`` key with a targeted UPDATE.

    The worker's hydrated KB instance is minutes stale by the time the loop
    finishes; a full-row ``save_to_database`` here would clobber concurrent
    admin edits (same race documented on ``update_kb_description``).
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                UPDATE knowledge_bases
                SET config = config #- '{source_config,needs_reindex}',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = CAST(:kb_id AS uuid)
                  AND updated_at = :expected_updated_at
                """
            ),
            {"kb_id": kb_id, "expected_updated_at": expected_updated_at},
        )
        await session.commit()


async def _reindex_files(kb: KnowledgeBase, *, kb_id: str, tenant_id: str) -> dict[str, int]:
    from framework.services.s3_service import get_s3_service

    files = await get_s3_service(tenant_id).list_kb_files(kb_id)
    if not files:
        raise ValueError("Knowledge base has no stored source files to reindex")

    documents_indexed = 0
    chunks_indexed = 0
    reindexed_document_ids: set[str] = set()
    existing_source_files_by_s3_key: dict[str, str] = {}
    for document in await kb.vector_db.list_documents():
        s3_key = document.get("s3_key")
        source_file = document.get("source_file")
        if not s3_key or not source_file:
            continue
        previous = existing_source_files_by_s3_key.setdefault(str(s3_key), str(source_file))
        if previous != str(source_file):
            raise ValueError(f"Stored source key '{s3_key}' has ambiguous indexed source identities")
    for entry in files:
        s3_key = entry["key"]
        result = await kb.process_file_incrementally(
            s3_key,
            force_reprocess=True,
            source_file=existing_source_files_by_s3_key.get(s3_key),
        )
        status = result.get("status")
        if status == "skipped_empty":
            # A stored file with zero extractable chunks is a permanent
            # property of the file, not a transient failure — treating it as
            # one would re-fail every retry at this same file and leave
            # ``needs_reindex`` set forever. Skip it (its identity is left out
            # of the reindexed set, so any chunks a previous non-empty version
            # indexed are pruned below) and let the job converge.
            logger.warning(
                f"Reindex skipped stored source '{s3_key}': no extractable chunks",
                event="knowledge_base_reindex_skipped_empty",
                data={"kb_id": kb_id, "s3_key": s3_key},
            )
            continue
        if status not in {"added", "updated"}:
            detail = result.get("message") or status or "unknown error"
            raise ValueError(f"Reindex failed for file '{s3_key}': {detail}")
        documents_indexed += 1
        chunks_indexed += int(result["chunk_count"])
        reindexed_document_ids.add(str(result["document_id"]))

    # A reindex converges the searchable index onto the stored source files.
    # Documents indexed under any other identity — e.g. the local staging-path
    # identity written by the synchronous create path, whose document_id
    # differs from the stored S3-key identity used here — are stale duplicates
    # of the stored sources and must not survive the reindex, or every search
    # returns each chunk twice.
    for document in await kb.vector_db.list_documents():
        document_id = str(document["document_id"])
        if document_id not in reindexed_document_ids:
            await kb.vector_db.delete_document_chunks(document_id)

    return {
        "documents_indexed": documents_indexed,
        "chunks_indexed": chunks_indexed,
    }


async def process_kb_reindex_job(
    *,
    ownership: BatchJobOwnership,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Re-chunk and re-embed every stored source file of one file-based KB.

    Each file is replaced per-document while the rest of the index stays
    searchable, so there is no atomic swap and no finalization marker: a crash
    or per-file failure leaves a mixed-fingerprint index that stays
    cache-invalid until a retried job converges it.
    """
    set_current_tenant(tenant_id)
    set_tenant_context(tenant_id)
    job_id = ownership.job_id

    raw_kb_id = request_payload.get("kb_id")
    if not isinstance(raw_kb_id, str):
        await mark_failed(ownership, "Reindex job has an invalid knowledge-base ID")
        return
    try:
        kb_id = _canonical_uuid(raw_kb_id, field_name="knowledge-base ID")
    except ValueError as exc:
        await mark_failed(ownership, str(exc))
        return
    try:
        kb = await KnowledgeBase.load_from_database(kb_id)
        if kb is None:
            raise ValueError(f"Knowledge base '{kb_id}' not found")
        if kb.source_type in {"url", "website"}:
            raise ValueError("Durable reindex supports file-based knowledge bases only")
        expected_updated_at = kb.updated_at
        await kb.initialize(load_source=False)

        result = await _reindex_files(kb, kb_id=kb_id, tenant_id=tenant_id)
        await _clear_reindex_flag(kb_id, expected_updated_at=expected_updated_at)
        await _complete_index_job(ownership, result)
        logger.info("Completed durable KB reindex", data={"job_id": job_id, "kb_id": kb_id, **result})
    except Exception as exc:  # noqa: BLE001 - worker must terminalize every reindex failure.
        safe_error = redact_text(f"Knowledge-base reindex failed: {exc}")
        with contextlib.suppress(Exception):
            await mark_failed(ownership, safe_error)
        logger.error(
            "KB reindex failed",
            event="knowledge_base_reindex_failed",
            data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
        )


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
