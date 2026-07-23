"""Durable knowledge-base refresh jobs backed by the shared batch worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import contextlib
import copy
from dataclasses import dataclass
from typing import Any, cast
import uuid
from uuid import UUID

import sqlalchemy as sa

from framework.batch.job_store import (
    JobMetadata,
    create_job_in_session,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    refresh_processing_lease,
    save_results,
)
from framework.database.connection import get_database, set_current_tenant
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()

KB_REFRESH_OPERATION = "kb_refresh"
REFRESH_FINALIZATION_KEY = "refresh_finalization"
SEARCHABLE_FINGERPRINT_KEY = "searchable_index_fingerprint"
SEARCHABLE_VERSION_KEY = "searchable_index_version"


@dataclass(frozen=True)
class RefreshJobSubmission:
    """Durable job identity returned by refresh submission."""

    job_id: str
    status: str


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


async def _claim_refresh_job(job_id: str) -> bool:
    if await mark_processing(job_id):
        return True
    job = await get_status(job_id)
    if not isinstance(job, dict) or job.get("status") != "processing":
        return False
    return await refresh_processing_lease(job_id)


async def _active_refresh_job(
    session: Any,
    *,
    tenant_id: str,
    idempotency_key: str,
) -> tuple[str, str] | None:
    result = await session.execute(
        sa.text(
            """
            SELECT id, status
            FROM batch_jobs
            WHERE metadata->>'operation' = :operation
              AND metadata->>'tenant_id' = :tenant_id
              AND metadata->>'idempotency_key' = :idempotency_key
              AND status IN ('queued', 'processing')
            ORDER BY created_at DESC
            LIMIT 1
            """
        ),
        {
            "operation": KB_REFRESH_OPERATION,
            "tenant_id": tenant_id,
            "idempotency_key": idempotency_key,
        },
    )
    row = result.first()
    return (str(row.id), str(row.status)) if row is not None else None


async def submit_refresh_job(
    *,
    kb: KnowledgeBase,
    user_id: str,
    tenant_id: str,
    force: bool,
) -> RefreshJobSubmission:
    """Create or deduplicate a durable refresh job for one authorized KB."""
    kb_id = _canonical_uuid(str(kb.id), field_name="knowledge-base ID")
    if kb.source_type != "website":
        raise ValueError("Durable refresh currently supports knowledge bases with website sources only")
    if not kb.source_paths:
        raise ValueError("Knowledge base has no website source URL configured")

    idempotency_key = f"kb-refresh:{kb_id}"
    job_id = str(uuid.uuid4())
    metadata = JobMetadata(
        operation=KB_REFRESH_OPERATION,
        config={"kb_id": kb_id, "force": force},
        tenant_id=tenant_id,
        idempotency_key=idempotency_key,
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": idempotency_key},
        )
        existing = await _active_refresh_job(
            session,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            await session.commit()
            return RefreshJobSubmission(job_id=existing[0], status=existing[1])

        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[{"kb_id": kb_id, "force": force}],
            metadata=metadata,
        )
        await session.commit()

    try:
        await _persist_queued_website_status(kb)
    except Exception as exc:  # noqa: BLE001 - queue durability must not be rolled back by status projection.
        logger.warning(
            "Queued KB refresh but could not persist the website status projection",
            event="knowledge_base_refresh_queue_projection_failed",
            data={"job_id": job_id, "kb_id": kb_id, "error_type": type(exc).__name__},
        )
    return RefreshJobSubmission(job_id=job_id, status="queued")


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


async def _complete_refresh_job(job_id: str, marker: dict[str, Any]) -> None:
    await save_results(
        job_id,
        [
            {
                "index": 0,
                "success": True,
                "result": {
                    "documents_indexed": marker["documents_indexed"],
                    "chunks_indexed": marker["chunks_indexed"],
                },
                "error": None,
            }
        ],
    )
    if await mark_completed(job_id):
        return
    job = await get_status(job_id)
    if not isinstance(job, dict) or job.get("status") != "completed":
        raise RuntimeError("Refresh job could not be marked completed")


async def _finalize_refresh_marker(kb: KnowledgeBase, *, job_id: str, marker: dict[str, Any]) -> None:
    validated = _validated_finalization_marker(marker, job_id=job_id)
    await _complete_refresh_job(job_id, validated)
    await _persist_website_status(
        kb,
        status="completed",
        clear_refresh_flags=True,
        searchable_index={
            SEARCHABLE_FINGERPRINT_KEY: validated[SEARCHABLE_FINGERPRINT_KEY],
            SEARCHABLE_VERSION_KEY: validated[SEARCHABLE_VERSION_KEY],
        },
    )


async def reconcile_refresh_finalization(
    kb: KnowledgeBase,
    *,
    job_id: str,
    job_status: str,
) -> bool:
    """Finish a published refresh when a worker died during finalization."""
    marker = _refresh_finalization_marker(kb)
    if marker is None or marker.get("job_id") != job_id or job_status not in {"processing", "completed"}:
        return False
    await _finalize_refresh_marker(kb, job_id=job_id, marker=marker)
    return True


async def process_kb_refresh_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Run one durable refresh through the existing KB refresh owner."""
    set_current_tenant(tenant_id)
    if not await _claim_refresh_job(job_id):
        logger.info("Skipping KB refresh job because it is no longer queued", data={"job_id": job_id})
        return

    raw_kb_id = request_payload.get("kb_id")
    if not isinstance(raw_kb_id, str):
        await mark_failed(job_id, "Refresh job has an invalid knowledge-base ID")
        return
    try:
        kb_id = _canonical_uuid(raw_kb_id, field_name="knowledge-base ID")
    except ValueError as exc:
        await mark_failed(job_id, str(exc))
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
            await _finalize_refresh_marker(kb, job_id=job_id, marker=pending_marker)
            logger.info("Recovered durable KB refresh finalization", data={"job_id": job_id, "kb_id": kb_id})
            return

        await kb.initialize(load_source=False)
        had_existing_index = (await kb.vector_db.document_count()) > 0
        force = request_payload.get("force")
        if not isinstance(force, bool):
            raise ValueError("Refresh job has an invalid force flag")
        await _persist_website_status(kb, status="processing")
        # A refresh is always a recrawl. The flag remains strict job metadata,
        # but passing False would let a cache-valid KB skip the website source
        # entirely and incorrectly terminalize the submitted refresh as empty.
        result = await _refresh_website(kb, force_rebuild=True)
        index_built = True
        finalization_marker = await _prepare_refresh_finalization(kb, job_id=job_id, result=result)
        index_published = True
        await _finalize_refresh_marker(kb, job_id=job_id, marker=finalization_marker)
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
            await mark_failed(job_id, safe_error)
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


__all__ = [
    "KB_REFRESH_OPERATION",
    "RefreshJobSubmission",
    "process_kb_refresh_job",
    "submit_refresh_job",
]
