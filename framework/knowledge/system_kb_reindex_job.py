"""Durable batch-worker ownership for periodic system knowledge-base reindexing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import sqlalchemy as sa

from framework.batch.job_store import (
    FAIL_ON_STALE_RECOVERY_POLICY,
    BatchJobClaimLost,
    BatchJobOwnership,
    JobMetadata,
    create_job_in_session,
    defer_processing_job,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
    save_results,
)
from framework.database.connection import get_database
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.knowledge.system_kbs import SystemKBCatalogBusy
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()

SYSTEM_KB_REINDEX_OPERATION = "system_kb_reindex"
SYSTEM_KB_REINDEX_IDEMPOTENCY_KEY = "system-kb-reindex"
SYSTEM_KB_REINDEX_TIMEOUT_SECONDS = 7200
SYSTEM_KB_REINDEX_LOCK_RETRY_BACKOFF_SECONDS = 30
SYSTEM_KB_REINDEX_LOCK_MAX_DEFERRALS = 120

# A reindex may crawl remote sites and issue embedding requests. Keep those
# effects sequential across tenants within each worker process even though the
# batch worker can dispatch unrelated background jobs concurrently.
_REINDEX_CONCURRENCY = asyncio.Semaphore(1)


@dataclass(frozen=True)
class SystemKBReindexSubmission:
    """Durable queue identity returned to the scheduled-job execution."""

    job_id: str
    status: str
    deduplicated: bool


def _validate_force_rebuild(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"force_rebuild must be a boolean, got {value!r}")
    return value


async def _active_reindex_job(session: Any, *, tenant_id: str) -> tuple[str, str] | None:
    result = await session.execute(
        sa.text(
            """
            SELECT id, status
            FROM batch_jobs
            WHERE metadata->>'tenant_id' = :tenant_id
              AND metadata->>'operation' = :operation
              AND status IN ('queued', 'processing')
            ORDER BY created_at, id
            LIMIT 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "operation": SYSTEM_KB_REINDEX_OPERATION,
        },
    )
    row = result.first()
    if row is None:
        return None
    return str(row.id), str(row.status)


async def enqueue_system_kb_reindex(
    *,
    tenant_id: str,
    force_rebuild: bool = False,
) -> SystemKBReindexSubmission:
    """Create or deduplicate one durable reindex job for a tenant."""
    force_rebuild = _validate_force_rebuild(force_rebuild)
    job_id = f"system_kb_reindex_{uuid4().hex}"
    lock_key = f"{tenant_id}:{SYSTEM_KB_REINDEX_IDEMPOTENCY_KEY}"
    metadata = JobMetadata(
        operation=SYSTEM_KB_REINDEX_OPERATION,
        config={
            "force_rebuild": force_rebuild,
            "stale_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY,
        },
        tenant_id=tenant_id,
        # The unique index retains terminal jobs too. Each scheduled generation
        # needs its own key; the tenant lock and active-job query deduplicate
        # concurrent submissions, including jobs from older workers.
        idempotency_key=f"{SYSTEM_KB_REINDEX_IDEMPOTENCY_KEY}:{job_id}",
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )

    db = await get_database()
    if db is None:
        raise RuntimeError(f"Tenant database unavailable for system KB reindex: {tenant_id}")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )
        existing = await _active_reindex_job(session, tenant_id=tenant_id)
        if existing is not None:
            await session.commit()
            return SystemKBReindexSubmission(job_id=existing[0], status=existing[1], deduplicated=True)

        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=None,
            items=[{"force_rebuild": force_rebuild}],
            metadata=metadata,
        )
        await session.commit()

    return SystemKBReindexSubmission(job_id=job_id, status="queued", deduplicated=False)


async def _run_reindex(*, tenant_id: str, force_rebuild: bool) -> dict[str, int]:
    from framework.knowledge.system_kbs import (  # noqa: PLC0415  # LAYER-1: tests patch framework.knowledge.system_kbs.reindex_system_kb_sources at its source; a module-level binding would bypass the patch
        load_tenant_system_kb_specs,
        reindex_system_kb_sources,
    )

    db = await get_database()
    if db is None:
        raise RuntimeError(f"Tenant database unavailable for system KB reindex: {tenant_id}")
    tenant_specs = await load_tenant_system_kb_specs(tenant_id)
    stats = await reindex_system_kb_sources(db, specs=tenant_specs, tenant=tenant_id, force_rebuild=force_rebuild)
    if stats["source_kbs_failed"]:
        raise RuntimeError(
            f"System KB reindex failed for {stats['source_kbs_failed']} of {stats['source_kbs_total']} "
            f"source-backed KB(s) in tenant {tenant_id}"
        )
    return stats


async def _complete_reindex_job(ownership: BatchJobOwnership, stats: dict[str, int]) -> None:
    await save_results(
        ownership,
        [{"index": 0, "success": True, "result": stats, "error": None}],
    )
    if await mark_completed(ownership):
        return
    job = await get_status(ownership.job_id)
    if not isinstance(job, dict) or job.get("status") != "completed":
        raise RuntimeError("System KB reindex job could not be marked completed")


async def process_system_kb_reindex_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str,
) -> None:
    """Claim and execute one queued system-KB reindex with a renewable lease."""
    # Wait before claiming so jobs queued behind another tenant remain safely
    # claimable and do not require a lease heartbeat while awaiting capacity.
    async with _REINDEX_CONCURRENCY:
        ownership = await mark_processing(job_id)
        if ownership is None:
            logger.info(
                "Skipping system KB reindex because the durable job is no longer queued",
                event="system_kb_reindex.job_not_queued",
                data={"job_id": job_id, "tenant_id": tenant_id},
            )
            return

        try:
            force_rebuild = _validate_force_rebuild(request_payload.get("force_rebuild", False))
            stats = await asyncio.wait_for(
                run_with_processing_lease(
                    _run_reindex(tenant_id=tenant_id, force_rebuild=force_rebuild),
                    ownership,
                ),
                timeout=SYSTEM_KB_REINDEX_TIMEOUT_SECONDS,
            )
            await _complete_reindex_job(ownership, stats)
            logger.info(
                "System KB reindex batch job completed",
                event="system_kb_reindex.completed",
                data={"job_id": job_id, "tenant_id": tenant_id, "force_rebuild": force_rebuild, **stats},
            )
        except BatchJobClaimLost:
            return
        except TimeoutError:
            await mark_failed(ownership, f"System KB reindex timed out after {SYSTEM_KB_REINDEX_TIMEOUT_SECONDS}s")
            logger.error(
                "System KB reindex batch job timed out",
                event="system_kb_reindex.timeout",
                data={
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "timeout_seconds": SYSTEM_KB_REINDEX_TIMEOUT_SECONDS,
                },
            )
        except SystemKBCatalogBusy as exc:
            safe_error = redact_text(str(exc))
            if ownership.generation >= SYSTEM_KB_REINDEX_LOCK_MAX_DEFERRALS:
                await mark_failed(ownership, safe_error)
                logger.error(
                    "System KB reindex exhausted catalog-lock deferrals",
                    event="system_kb_reindex.catalog_busy_exhausted",
                    data={
                        "job_id": job_id,
                        "tenant_id": tenant_id,
                        "claim_generation": ownership.generation,
                    },
                )
                return
            deferred = await defer_processing_job(
                ownership,
                safe_error,
                delay_seconds=SYSTEM_KB_REINDEX_LOCK_RETRY_BACKOFF_SECONDS,
            )
            if deferred:
                logger.warning(
                    "System KB reindex deferred behind catalog convergence",
                    event="system_kb_reindex.catalog_busy_requeued",
                    data={"job_id": job_id, "tenant_id": tenant_id},
                )
                return
            logger.warning(
                "System KB reindex catalog deferral lost its processing claim",
                event="system_kb_reindex.catalog_busy_claim_lost",
                data={"job_id": job_id, "tenant_id": tenant_id},
            )
            return
        except Exception as exc:
            await mark_failed(ownership, redact_text(str(exc)))
            raise


__all__ = [
    "SYSTEM_KB_REINDEX_OPERATION",
    "SYSTEM_KB_REINDEX_TIMEOUT_SECONDS",
    "SystemKBReindexSubmission",
    "enqueue_system_kb_reindex",
    "process_system_kb_reindex_job",
]
