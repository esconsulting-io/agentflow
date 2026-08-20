# pyright: reportArgumentType=false
"""
Handlers for scheduled job types.

Each handler receives (tenant_id, config_json) and returns
an optional result dict. Registered via register_job_handler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from config.settings import (
    AGENT_LAB_TRACE_PHASE_RETENTION_DAYS,
    KB_PROCESSING_STALE_THRESHOLD_SECONDS,
    LLM_REQUEST_SNAPSHOT_RETENTION_DAYS,
    RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE,
    RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT,
)
from framework.database.connection import get_async_session
from framework.extensions.contributions import (
    ExtensionContributionError,
    ExtensionScheduledJobContribution,
    extension_contribution_registry,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.runtime_scope_policy_snapshot_service import RuntimeScopePolicySnapshotService
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

# Canonical per-tenant scheduled jobs. Seeded into each tenant's ``scheduled_jobs``
# table during tenant bootstrap (idempotent, one row per (tenant, job_type)).
# ``schedule`` is a standard 5-field cron expression evaluated in ``timezone``.
DEFAULT_SCHEDULED_JOBS: tuple[dict[str, Any], ...] = (
    {"job_type": "kb_processing_reaper", "schedule": "*/10 * * * *", "timezone": "UTC"},
    {"job_type": "kb_creation_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "system_kb_reindex", "schedule": "0 6 * * 0", "timezone": "UTC"},
    {"job_type": "sleep_time_memory_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "llm_request_snapshot_reaper", "schedule": "30 3 * * *", "timezone": "UTC"},
    {"job_type": "agent_lab_trace_phase_reaper", "schedule": "45 3 * * *", "timezone": "UTC"},
    {"job_type": "runtime_scope_policy_snapshot_reaper", "schedule": "15 4 * * *", "timezone": "UTC"},
    {"job_type": "budget_period_partitions", "schedule": "17 * * * *", "timezone": "UTC"},
    {"job_type": "budget_schema_activation", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "budget_usage_rollup", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "budget_counter_reconciliation", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "budget_redis_recovery", "schedule": "* * * * *", "timezone": "UTC"},
)


def _extension_scheduled_jobs() -> tuple[ExtensionScheduledJobContribution, ...]:
    """Return validated extension jobs, rejecting ownership collisions."""
    builtin_job_types = {spec["job_type"] for spec in DEFAULT_SCHEDULED_JOBS}
    extension_jobs = extension_contribution_registry.scheduled_jobs()
    conflicts = sorted(job.job_type for job in extension_jobs if job.job_type in builtin_job_types)
    if conflicts:
        raise ExtensionContributionError(f"extension scheduled jobs collide with built-in job types: {conflicts}")
    return extension_jobs


def get_scheduled_job_specs() -> tuple[dict[str, Any], ...]:
    """Return built-in and extension job specs in deterministic order."""
    return DEFAULT_SCHEDULED_JOBS + tuple(
        {"job_type": job.job_type, "schedule": job.schedule, "timezone": job.timezone}
        for job in _extension_scheduled_jobs()
    )


def _resolve_kb_stale_threshold_seconds(config: dict[str, Any]) -> int:
    """Resolve the KB processing staleness threshold (seconds) from job config.

    Honors a configured ``stale_threshold_seconds`` whenever it is a positive int;
    falls back to ``KB_PROCESSING_STALE_THRESHOLD_SECONDS`` only when the key is
    genuinely unset. A non-positive or non-int value is invalid config, so reject it.
    """
    threshold = config.get("stale_threshold_seconds")
    if threshold is None:
        return KB_PROCESSING_STALE_THRESHOLD_SECONDS
    if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold <= 0:
        raise ValueError(f"stale_threshold_seconds must be a positive integer, got {threshold!r}")
    return threshold


@dataclass(frozen=True)
class _StrandedWebsiteIngestion:
    kb_id: str
    kb_name: str
    is_active: bool
    processing_status: str
    has_documents: bool
    updated_at: datetime | None = None
    provisional_publication_protocol: str | None = None


async def _get_stranded_website_ingestions(threshold_seconds: int) -> list[_StrandedWebsiteIngestion]:
    """Fetch website-source ingestions with no progress past the threshold.

    ``updated_at`` auto-bumps on every status write, so it is a reliable clock for
    "no progress since". No ``tenant_id`` filter is needed: AgentFlow is
    database-per-tenant, ``get_async_session`` resolves the current tenant's own
    database from the tenant context the worker enters in ``poll_tenant``, and the
    ``knowledge_bases`` table has no ``tenant_id`` column.
    """
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT id, name, is_active, "
                "config->'source_config'->'website'->>'processing_status' AS processing_status, "
                "EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id = knowledge_bases.id) AS has_documents, "
                "updated_at, "
                "config->'source_config'->'website'->>'provisional_publication_protocol' "
                "AS provisional_publication_protocol "
                "FROM knowledge_bases "
                "WHERE config->'source_config'->'website'->>'processing_status' "
                "IN ('queued', 'processing', 'cleanup_pending', 'publish_pending') "
                "AND updated_at < now() - (:threshold * interval '1 second')"
            ),
            {"threshold": threshold_seconds},
        )
        return [
            _StrandedWebsiteIngestion(
                kb_id=str(row.id),
                kb_name=str(row.name),
                is_active=bool(row.is_active),
                processing_status=str(row.processing_status),
                has_documents=bool(row.has_documents),
                updated_at=row.updated_at,
                provisional_publication_protocol=(
                    str(row.provisional_publication_protocol) if row.provisional_publication_protocol else None
                ),
            )
            for row in result.fetchall()
        ]


async def handle_kb_processing_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    """Terminalize stale website ingestion without hiding a published index."""
    from framework.knowledge.creation_runtime import register_kb_in_registry
    from framework.knowledge.kb_lifecycle import delete_kb_resources_by_identity
    from framework.knowledge.kb_lookup import (
        load_knowledge_base_without_initialization,
        load_provisional_knowledge_base_without_initialization,
    )
    from framework.knowledge.kb_persistence import (
        WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
        claim_stale_provisional_website_ingestion,
        publish_provisional_website_ingestion,
        save_website_processing_status_best_effort,
    )

    threshold_seconds = _resolve_kb_stale_threshold_seconds(config)
    logger.info(f"Running kb_processing_reaper for tenant {tenant_id} (threshold {threshold_seconds}s)")

    stranded_ingestions = await _get_stranded_website_ingestions(threshold_seconds)
    if not stranded_ingestions:
        return {"reaped": 0, "results": []}

    fail_message = f"ingestion did not complete; marked failed by reaper after stale threshold ({threshold_seconds}s)"
    results = []
    for ingestion in stranded_ingestions:
        recoverable_atomic_publication = ingestion.processing_status == "publish_pending" or (
            ingestion.processing_status == "processing"
            and ingestion.provisional_publication_protocol == WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL
        )
        if not ingestion.is_active and recoverable_atomic_publication and ingestion.has_documents:
            kb = await load_provisional_knowledge_base_without_initialization(ingestion.kb_id)
            if kb is None:
                logger.warning(
                    f"kb_processing_reaper could not load pending publication {ingestion.kb_id} (tenant {tenant_id})"
                )
                results.append({"kb_id": ingestion.kb_id, "status": "not_found"})
                continue
            published = await publish_provisional_website_ingestion(
                ingestion.kb_id,
                expected_status=ingestion.processing_status,
                expected_updated_at=ingestion.updated_at,
                required_protocol=(
                    WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL if ingestion.processing_status == "processing" else None
                ),
            )
            if not published:
                results.append({"kb_id": ingestion.kb_id, "status": "state_changed"})
                continue
            source_config = dict(kb.source_config or {})
            website_config = dict(source_config.get("website") or {})
            website_config["processing_status"] = "completed"
            website_config.pop("processing_error", None)
            source_config["website"] = website_config
            kb.source_config = source_config
            try:
                await register_kb_in_registry(kb)

                from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

                invalidate_tenant_prompt_block_cache(tenant_id)
            except Exception as exc:  # noqa: BLE001 - publication is durable; report failed runtime wiring.
                logger.error(
                    "Recovered website publication but runtime finalization failed",
                    event="knowledge_base_publication_finalization_failed",
                    data={"kb_id": ingestion.kb_id, "error_type": type(exc).__name__},
                )
                results.append({"kb_id": ingestion.kb_id, "status": "published_wiring_failed"})
                continue
            results.append({"kb_id": ingestion.kb_id, "status": "published"})
            continue

        if not ingestion.is_active and ingestion.processing_status != "cleanup_pending":
            claimed = await claim_stale_provisional_website_ingestion(
                ingestion.kb_id,
                expected_status=ingestion.processing_status,
                expected_updated_at=ingestion.updated_at,
            )
            results.append(
                {
                    "kb_id": ingestion.kb_id,
                    "status": "cleanup_pending" if claimed else "state_changed",
                }
            )
            continue

        if not ingestion.is_active:
            try:
                cleanup = await delete_kb_resources_by_identity(
                    kb_id=ingestion.kb_id,
                    kb_name=ingestion.kb_name,
                )
            except Exception as exc:  # noqa: BLE001 - one stale ingestion must not block the tenant sweep.
                logger.error(
                    "Could not remove stale provisional website ingestion",
                    event="knowledge_base_provisional_cleanup_failed",
                    data={"kb_id": ingestion.kb_id, "error_type": type(exc).__name__},
                )
                results.append({"kb_id": ingestion.kb_id, "status": "cleanup_failed"})
                continue
            results.append(
                {
                    "kb_id": ingestion.kb_id,
                    "status": "deleted" if cleanup.verified else "deleted_with_cleanup_errors",
                }
            )
            continue

        kb = await load_knowledge_base_without_initialization(ingestion.kb_id)
        if kb is None:
            logger.warning(f"kb_processing_reaper could not load stranded KB {ingestion.kb_id} (tenant {tenant_id})")
            results.append({"kb_id": ingestion.kb_id, "status": "not_found"})
            continue
        saved = await save_website_processing_status_best_effort(kb, "failed", fail_message)
        results.append({"kb_id": ingestion.kb_id, "status": "failed" if saved else "save_failed"})

    reaped = sum(
        1 for result in results if result["status"] in {"failed", "deleted", "deleted_with_cleanup_errors", "published"}
    )
    logger.info(f"kb_processing_reaper terminalized {reaped} stranded website ingestion(s) for tenant {tenant_id}")
    return {"reaped": reaped, "results": results}


def _resolve_positive_int_config(config: dict[str, Any], key: str, default: int) -> int:
    """Resolve a positive integer job config value with a fail-closed default."""
    value = config.get(key)
    if value is None:
        return default
    # bool is an int subclass; reject it while accepting int subclasses used by config wrappers.
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{key} must be a positive integer (bool excluded), got {value!r}")
    return value


def _resolve_snapshot_retention_days(config: dict[str, Any]) -> int:
    """Resolve the LLM request-snapshot retention window (days) from job config.

    Honors a configured ``retention_days`` whenever it is a positive int; falls
    back to ``LLM_REQUEST_SNAPSHOT_RETENTION_DAYS`` only when the key is genuinely
    unset. A non-positive or non-int value is invalid config, so reject it.
    """
    return _resolve_positive_int_config(config, "retention_days", LLM_REQUEST_SNAPSHOT_RETENTION_DAYS)


def _resolve_agent_lab_trace_phase_retention_days(config: dict[str, Any]) -> int:
    """Resolve Agent Lab trace-phase retention (days) from job config."""
    return _resolve_positive_int_config(config, "retention_days", AGENT_LAB_TRACE_PHASE_RETENTION_DAYS)


def _required_rowcount(result: Any, *, job_type: str, step: str) -> int:
    rowcount = getattr(result, "rowcount", None)
    if rowcount is None:
        raise RuntimeError(f"{job_type} {step} did not report rowcount")
    count = int(rowcount)
    if count < 0:
        raise RuntimeError(f"{job_type} {step} reported negative rowcount")
    return count


async def handle_llm_request_snapshot_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete request snapshots past the retention window, then sweep orphan blobs.

    Snapshots age out first; a blob is content-addressed and shared across many
    snapshots, so it is removed only once no surviving snapshot references its
    hash (as either ``system_hash`` or ``tools_hash``).
    """
    retention_days = _resolve_snapshot_retention_days(config)
    logger.info(f"Running llm_request_snapshot_reaper for tenant {tenant_id} (retention {retention_days}d)")

    try:
        # Keep snapshot pruning and orphan-blob sweeping in one transaction:
        # a worker crash before commit rolls both DELETEs back for the next run.
        async with get_async_session() as session, session.begin():
            snapshots_result = await session.execute(
                text("DELETE FROM llm_request_snapshots WHERE created_at < now() - (:days * interval '1 day')"),
                {"days": retention_days},
            )
            blobs_result = await session.execute(
                text(
                    "DELETE FROM llm_request_blobs b "
                    "WHERE NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.system_hash = b.hash) "
                    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.messages_hash = b.hash) "
                    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.tools_hash = b.hash)"
                )
            )
            deleted_snapshots = _required_rowcount(
                snapshots_result, job_type="llm_request_snapshot_reaper", step="snapshot delete"
            )
            deleted_blobs = _required_rowcount(blobs_result, job_type="llm_request_snapshot_reaper", step="blob delete")
    except (RuntimeError, SQLAlchemyError) as exc:
        logger.error(
            f"llm_request_snapshot_reaper failed for tenant {tenant_id}: {exc}",
            event="llm_request_snapshot_reaper.failed",
            data={
                "tenant_id": tenant_id,
                "retention_days": retention_days,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        raise

    logger.info(
        f"llm_request_snapshot_reaper deleted {deleted_snapshots} snapshot(s) and "
        f"{deleted_blobs} orphan blob(s) for tenant {tenant_id}"
    )
    return {"deleted_snapshots": deleted_snapshots, "deleted_blobs": deleted_blobs}


async def handle_agent_lab_trace_phase_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete retained trace phase rows, then sweep orphan payload blobs.

    The part-type predicate keeps pruning away from visible timeline rows. No
    conversation-scoping predicate is needed: ``phase_request`` / ``phase_response``
    rows are persisted only when ``persist_trace_phases`` is set — that is, for
    Agent Lab child lanes or turns whose request opted into ``debug`` (see the
    chat / direct-run handlers). Retention is those rows' single lifecycle clock,
    so unfiltered pruning by ``started_at`` only ever touches debug/Agent-Lab
    phase rows. Re-scoping to ``origin_type = 'agent_lab'`` would instead strand
    debug-request phase rows forever.
    """
    retention_days = _resolve_agent_lab_trace_phase_retention_days(config)
    logger.info(f"Running agent_lab_trace_phase_reaper for tenant {tenant_id} (retention {retention_days}d)")

    try:
        async with get_async_session() as session, session.begin():
            parts_result = await session.execute(
                text(
                    "DELETE FROM conversation_parts cp "
                    "WHERE cp.part_type IN ('phase_request', 'phase_response') "
                    "AND cp.started_at < now() - (:days * interval '1 day')"
                ),
                {"days": retention_days},
            )
            orphan_payloads_result = await session.execute(
                text(
                    "DELETE FROM agent_lab_trace_phase_payloads p "
                    "WHERE NOT EXISTS (SELECT 1 FROM conversation_parts cp WHERE cp.id = p.part_id)"
                )
            )
            blobs_result = await session.execute(
                text(
                    "DELETE FROM agent_lab_trace_phase_blobs b "
                    "WHERE NOT EXISTS ("
                    "SELECT 1 FROM agent_lab_trace_phase_payloads p WHERE p.content_hash = b.hash"
                    ")"
                )
            )
            deleted_parts = _required_rowcount(
                parts_result, job_type="agent_lab_trace_phase_reaper", step="phase part delete"
            )
            deleted_orphan_payloads = _required_rowcount(
                orphan_payloads_result, job_type="agent_lab_trace_phase_reaper", step="orphan payload delete"
            )
            deleted_blobs = _required_rowcount(
                blobs_result, job_type="agent_lab_trace_phase_reaper", step="blob delete"
            )
    except (RuntimeError, SQLAlchemyError) as exc:
        logger.error(
            f"agent_lab_trace_phase_reaper failed for tenant {tenant_id}: {exc}",
            event="agent_lab_trace_phase_reaper.failed",
            data={
                "tenant_id": tenant_id,
                "retention_days": retention_days,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        raise

    logger.info(
        f"agent_lab_trace_phase_reaper deleted {deleted_parts} phase part(s), "
        f"{deleted_orphan_payloads} orphan payload link(s), and {deleted_blobs} orphan blob(s) "
        f"for tenant {tenant_id}"
    )
    return {
        "deleted_parts": deleted_parts,
        "deleted_orphan_payloads": deleted_orphan_payloads,
        "deleted_blobs": deleted_blobs,
    }


async def handle_runtime_scope_policy_snapshot_reaper(tenant_id: str, _config: dict[str, Any]) -> dict[str, int | bool]:
    """Prune several bounded transactions and signal when the run ceiling may leave backlog."""
    service = RuntimeScopePolicySnapshotService()
    deleted_total = 0
    batches = 0
    backlog_may_remain = False
    while deleted_total < RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT:
        requested = min(
            RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE,
            RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT - deleted_total,
        )
        deleted = await service.cleanup_expired(tenant_name=tenant_id, limit=requested)
        if deleted < 0 or deleted > requested:
            raise RuntimeError("Runtime scope policy snapshot cleanup returned an invalid batch count.")
        batches += 1
        deleted_total += deleted
        if deleted < requested:
            break
    else:
        backlog_may_remain = True

    logger.info(
        f"runtime_scope_policy_snapshot_reaper deleted {deleted_total} snapshot(s) "
        f"in {batches} batch(es) for tenant {tenant_id}; backlog_may_remain={backlog_may_remain}"
    )
    return {
        "deleted_snapshots": deleted_total,
        "batches": batches,
        "backlog_may_remain": backlog_may_remain,
    }


async def handle_kb_creation_recovery(tenant_id: str, _config: dict[str, Any]) -> dict[str, int]:
    """Recover stale creation leases and enforce retained-input expiry."""
    from framework.knowledge.creation import creation_operations_enabled, recover_creation_operations

    if not creation_operations_enabled():
        return {"recovered": 0, "cleaned": 0, "expired": 0, "escalated": 0}
    result = await recover_creation_operations(tenant_id)
    logger.info(
        "Knowledge-base creation recovery scan completed",
        event="knowledge_base_creation_recovery_completed",
        data={"tenant_id": tenant_id, **result},
    )
    return result


async def handle_system_kb_reindex(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Enqueue effectful system-KB work onto the durable batch worker."""
    force_rebuild = config.get("force_rebuild", False)
    if not isinstance(force_rebuild, bool):
        raise ValueError(f"force_rebuild must be a boolean, got {force_rebuild!r}")

    from framework.knowledge.system_kb_reindex_job import enqueue_system_kb_reindex

    submission = await enqueue_system_kb_reindex(tenant_id=tenant_id, force_rebuild=force_rebuild)
    logger.info(
        "System KB scheduled reindex queued",
        event="system_kb_reindex.queued",
        data={
            "tenant_id": tenant_id,
            "force_rebuild": force_rebuild,
            "batch_job_id": submission.job_id,
            "batch_job_status": submission.status,
            "deduplicated": submission.deduplicated,
        },
    )
    return {
        "batch_job_id": submission.job_id,
        "batch_job_status": submission.status,
        "deduplicated": submission.deduplicated,
    }


async def handle_sleep_time_memory_recovery(tenant_id: str, _config: dict[str, Any]) -> dict[str, int]:
    """Requeue settled conversations after a worker or process interruption."""
    from framework.memory.sleep_time import CREATION_DELAY_SECONDS, schedule_memory_creation

    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT id, owner_user_id, agent_id "
                "FROM conversations "
                "WHERE is_active = true "
                "AND owner_user_id IS NOT NULL "
                "AND updated_at <= now() - (:delay * interval '1 second') "
                "ORDER BY updated_at ASC "
                "LIMIT 100"
            ),
            {"delay": CREATION_DELAY_SECONDS},
        )
        conversations = result.mappings().all()

    for row in conversations:
        schedule_memory_creation(
            str(row["id"]),
            str(row["owner_user_id"]),
            tenant_id,
            str(row["agent_id"]) if row["agent_id"] is not None else None,
        )
    return {"scheduled": len(conversations)}


async def handle_budget_usage_rollup(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Project bounded settled-event pages without sharing admission capacity."""

    batch_size = config.get("batch_size", 500)
    max_batches = config.get("max_batches", 10)
    for name, value in (("batch_size", batch_size), ("max_batches", max_batches)):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{name} must be a positive integer, got {value!r}")
    from framework.budget.rollups import (
        MAX_ROLLUP_BATCH_SIZE,
        project_next_usage_rollup_batch_in_session,
    )

    if batch_size > MAX_ROLLUP_BATCH_SIZE:
        raise ValueError(f"batch_size cannot exceed {MAX_ROLLUP_BATCH_SIZE}")
    scanned = 0
    applied = 0
    batches = 0
    for _index in range(max_batches):
        async with get_async_session() as session, session.begin():
            result = await project_next_usage_rollup_batch_in_session(
                session,
                limit=batch_size,
            )
        if result.scanned_events == 0:
            break
        scanned += result.scanned_events
        applied += result.applied_projections
        batches += 1
        if result.scanned_events < batch_size:
            break
    logger.info(
        "Budget usage rollup completed",
        event="budget_usage_rollup.completed",
        data={
            "tenant_id": tenant_id,
            "batches": batches,
            "scanned_events": scanned,
            "applied_projections": applied,
        },
    )
    return {
        "batches": batches,
        "scanned_events": scanned,
        "applied_projections": applied,
    }


async def handle_budget_period_partitions(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    """Keep the partitioned budget tables covering the current and next month.

    Migration 0195 seeds only two months and there is deliberately no default
    partition, so without this job every budget write would fail closed once the
    seeded window elapsed.  ``CREATE TABLE IF NOT EXISTS`` makes the steady-state
    run a no-op that takes no lock beyond the catalog lookup.
    """

    from framework.budget.partitions import ensure_current_budget_period_partitions_in_session

    async with get_async_session() as session, session.begin():
        months = await ensure_current_budget_period_partitions_in_session(session)
    covered = [month.isoformat() for month in months]
    logger.info(
        "Budget period partitions ensured",
        event="budget_period_partitions.ensured",
        data={"tenant_id": tenant_id, "months": covered},
    )
    return {"months": covered}


async def handle_budget_schema_activation(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Advance the bounded legacy-attribution and writer-fenced cutover."""

    batch_size = config.get("batch_size", 500)
    # Admission is fail-closed until this completes, so every minute spent not
    # backfilling is a minute of refused provider calls. The old ceiling of ten
    # batches did about two seconds of work per minute-long tick; the bound that
    # matters is wall clock, kept just under the tick so runs do not pile up.
    max_batches = config.get("max_batches", 500)
    max_seconds = config.get("max_seconds", 45)
    for name, value in (("batch_size", batch_size), ("max_batches", max_batches)):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{name} must be a positive integer, got {value!r}")
    if not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool) or max_seconds <= 0:
        raise ValueError(f"max_seconds must be a positive number, got {max_seconds!r}")
    from framework.budget.activation import (
        MAX_ACTIVATION_BATCH_SIZE,
        advance_budget_schema_activation_in_session,
    )

    if batch_size > MAX_ACTIVATION_BATCH_SIZE:
        raise ValueError(f"batch_size cannot exceed {MAX_ACTIVATION_BATCH_SIZE}")
    totals = {
        "rows_backfilled": 0,
        "rollup_events_scanned": 0,
        "waiting_on_legacy_outbox": 0,
    }
    state = "unknown"
    activated = False
    batches = 0
    deadline = time.monotonic() + max_seconds
    for _index in range(max_batches):
        async with get_async_session() as session, session.begin():
            result = await advance_budget_schema_activation_in_session(
                session,
                batch_size=batch_size,
            )
        batches += 1
        state = result.state
        activated = result.activated
        totals["rows_backfilled"] += result.rows_backfilled
        totals["rollup_events_scanned"] += result.rollup_events_scanned
        totals["waiting_on_legacy_outbox"] = result.waiting_on_legacy_outbox
        if activated or state in {"failed", "leased", "catching_up"}:
            break
        if result.rows_backfilled == 0 and result.rollup_events_scanned == 0:
            break
        if time.monotonic() >= deadline:
            break
    logger.info(
        "Budget schema activation advanced",
        event="budget_schema_activation.advanced",
        data={"tenant_id": tenant_id, "state": state, "activated": activated, "batches": batches, **totals},
    )
    return {"state": state, "activated": activated, "batches": batches, **totals}


async def handle_budget_counter_reconciliation(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Advance bounded monthly counter projections outside provider requests."""

    batch_size = config.get("batch_size", 500)
    max_batches = config.get("max_batches", 10)
    for name, value in (("batch_size", batch_size), ("max_batches", max_batches)):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{name} must be a positive integer, got {value!r}")
    from framework.budget.reconciliation import (
        MAX_COUNTER_RECONCILIATION_BATCH,
        fold_next_budget_counter_batch_in_session,
    )

    if batch_size > MAX_COUNTER_RECONCILIATION_BATCH:
        raise ValueError(f"batch_size cannot exceed {MAX_COUNTER_RECONCILIATION_BATCH}")
    folded = 0
    batches = 0
    for _index in range(max_batches):
        async with get_async_session() as session, session.begin():
            batch_folded = await fold_next_budget_counter_batch_in_session(
                session,
                limit=batch_size,
            )
        if batch_folded == 0:
            break
        folded += batch_folded
        batches += 1
    logger.info(
        "Budget counter reconciliation completed",
        event="budget_counter_reconciliation.completed",
        data={"tenant_id": tenant_id, "batches": batches, "folded_events": folded},
    )
    return {"batches": batches, "folded_events": folded}


async def handle_budget_redis_recovery(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Publish/fence Redis epochs and reclaim old grants through bounded durable proof."""

    batch_size = config.get("batch_size", 500)
    max_batches = config.get("max_batches", 10)
    for name, value in (("batch_size", batch_size), ("max_batches", max_batches)):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{name} must be a positive integer, got {value!r}")
    from config.settings import (
        AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS,
        AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS,
        REDIS_URL,
        settings,
    )
    from framework.budget.escrow import create_budget_redis_client
    from framework.budget.identity import TenantShardIdentity
    from framework.budget.recovery import return_idle_budget_capacity, run_budget_redis_recovery
    from framework.database.connection import get_database

    if not REDIS_URL:
        raise RuntimeError("Budget Redis recovery requires REDIS_URL")
    database = await get_database()
    redis_client = create_budget_redis_client(
        REDIS_URL,
        max_connections=4,
        pool_wait_seconds=AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS / 1000,
        socket_timeout_seconds=AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS / 1000,
    )
    shard = TenantShardIdentity.from_tenant_database(
        environment=settings.ENVIRONMENT,
        tenant_database=tenant_id,
    )
    try:
        result = await run_budget_redis_recovery(
            session_factory=database.async_session_factory,
            redis_client=redis_client,
            shard=shard,
            batch_size=batch_size,
            max_batches=max_batches,
        )
        # A reservation is charged the moment it is taken and given back only by
        # a settle or a release, so an operation that dies in between holds it
        # for the rest of the period. Release those before sweeping, so the
        # capacity they were holding is visible to the sweep in the same pass.
        from framework.budget.enforcement import release_expired_budget_operations_in_session

        async with database.async_session_factory() as session:
            released_operations = await release_expired_budget_operations_in_session(session, limit=batch_size)
            await session.commit()

        # Capacity lent to Redis counts against the cap until it comes back, and
        # nothing returns it once a counter goes quiet. Sweeping here keeps that
        # remainder from holding a small cap for the rest of the period.
        idle = await return_idle_budget_capacity(
            session_factory=database.async_session_factory,
            redis_client=redis_client,
            shard=shard,
            limit=batch_size,
        )
    finally:
        await redis_client.aclose()
    return {
        "released_expired_operations": released_operations,
        "idle_counters_examined": idle.counters_examined,
        "idle_counters_returned": idle.counters_returned,
        "idle_returned_usd": float(idle.returned_usd),
        "published_namespaces": result.published_namespaces,
        "retained_balances": result.retained_balances,
        "fenced_grants": result.fenced_grants,
        "folded_events": result.folded_events,
        "reclaimed_balances": result.reclaimed_balances,
        "activated": result.activated,
        "state": result.progress.state,
    }


def register_all_handlers() -> None:
    extension_jobs = _extension_scheduled_jobs()
    register_job_handler("kb_processing_reaper", handle_kb_processing_reaper)
    register_job_handler("kb_creation_recovery", handle_kb_creation_recovery)
    register_job_handler("system_kb_reindex", handle_system_kb_reindex)
    register_job_handler("sleep_time_memory_recovery", handle_sleep_time_memory_recovery)
    register_job_handler("llm_request_snapshot_reaper", handle_llm_request_snapshot_reaper)
    register_job_handler("agent_lab_trace_phase_reaper", handle_agent_lab_trace_phase_reaper)
    register_job_handler("runtime_scope_policy_snapshot_reaper", handle_runtime_scope_policy_snapshot_reaper)
    register_job_handler("budget_period_partitions", handle_budget_period_partitions)
    register_job_handler("budget_schema_activation", handle_budget_schema_activation)
    register_job_handler("budget_usage_rollup", handle_budget_usage_rollup)
    register_job_handler("budget_counter_reconciliation", handle_budget_counter_reconciliation)
    register_job_handler("budget_redis_recovery", handle_budget_redis_recovery)
    for job in extension_jobs:
        register_job_handler(job.job_type, job.handler)
