# pyright: reportArgumentType=false
"""
Handlers for scheduled job types.

Each handler receives (tenant_id, config_json) and returns
an optional result dict. Registered via register_job_handler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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
from framework.database._wiki_mixin import WIKI_PAGE_VERSION_RETENTION_DAYS
from framework.database.connection import get_async_session, get_database
from framework.extensions.contributions import (
    ExtensionContributionError,
    ExtensionScheduledJobContribution,
    extension_contribution_registry,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.runtime_scope_policy_snapshot_service import RuntimeScopePolicySnapshotService
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

# Maximum conversations one sleep-time recovery tick may requeue. Selected rows
# hold a cursor behind the conversation's part-sequence counter, so this is a
# spend/concurrency ceiling far more than a scan budget; operators can lower it
# per tenant with the job config key ``scan_limit`` while resuming a cohort. It
# caps dispatch, not the tick's read cost — see docs/maintenance-progress.md.
SLEEP_TIME_RECOVERY_SCAN_LIMIT = 100

# Canonical per-tenant scheduled jobs. Seeded into each tenant's ``scheduled_jobs``
# table during tenant bootstrap (idempotent, one row per (tenant, job_type)).
# ``schedule`` is a standard 5-field cron expression evaluated in ``timezone``.
# The provider-extensible budget jobs are deliberately absent: that subsystem is
# reverted, and leaving them scheduled would keep activation, rollup projection
# and Redis recovery running against a schema nothing else uses. Migration 0199
# deactivates the rows they already seeded into each tenant.
DEFAULT_SCHEDULED_JOBS: tuple[dict[str, Any], ...] = (
    {"job_type": "funder_reservation_recovery", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "funder_settlement_delivery", "schedule": "* * * * *", "timezone": "UTC"},
    # Bounded oldest-first polling; each healthy funder is checked once/hour.
    # Checkpointed recovery resumes on the next minute, not the next hour.
    {"job_type": "funder_hourly_reconciliation", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "usage_summary_daily", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "kb_processing_reaper", "schedule": "*/10 * * * *", "timezone": "UTC"},
    {"job_type": "kb_creation_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "system_kb_reindex", "schedule": "0 6 * * 0", "timezone": "UTC"},
    {"job_type": "sleep_time_memory_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "llm_request_snapshot_reaper", "schedule": "30 3 * * *", "timezone": "UTC"},
    {"job_type": "agent_lab_trace_phase_reaper", "schedule": "45 3 * * *", "timezone": "UTC"},
    {"job_type": "runtime_scope_policy_snapshot_reaper", "schedule": "15 4 * * *", "timezone": "UTC"},
    {"job_type": "wiki_page_version_reaper", "schedule": "30 4 * * *", "timezone": "UTC"},
    {"job_type": "sleep_time_maintenance_reconciliation", "schedule": "*/15 * * * *", "timezone": "UTC"},
)


def _extension_scheduled_jobs() -> tuple[ExtensionScheduledJobContribution, ...]:
    """Return validated extension jobs, rejecting ownership collisions."""
    # Topics settings own their optional job's lifecycle and cadence. It must
    # not be seeded/repaired as a mandatory default, but its name stays reserved.
    builtin_job_types = {spec["job_type"] for spec in DEFAULT_SCHEDULED_JOBS} | {"conversation_topics"}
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


def _positive_job_int(config: dict[str, Any], key: str, default: int) -> int:
    """Read a positive integer bound from job config, rejecting anything else."""
    value = config.get(key)
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{key} must be a positive integer, got {value!r}")
    return value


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
                "config->'source_config'->>'processing_status' AS processing_status, "
                "EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id = knowledge_bases.id) AS has_documents, "
                "updated_at, "
                "config->'source_config'->'website'->>'provisional_publication_protocol' "
                "AS provisional_publication_protocol "
                "FROM knowledge_bases "
                "WHERE config->>'source_type' = 'website' AND config->'source_config'->>'processing_status' "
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
            source_config["processing_status"] = "ready"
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
                    include_legacy_uploads=False,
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


async def handle_wiki_page_version_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Purge personal wiki history and trash entries past the retention window."""
    retention_days = _resolve_positive_int_config(config, "retention_days", WIKI_PAGE_VERSION_RETENTION_DAYS)
    db = await get_database()
    deleted = await db.purge_expired_wiki_page_versions(retention_days=retention_days)
    logger.info(
        f"wiki_page_version_reaper deleted {deleted} version(s) for tenant {tenant_id}",
        event="wiki_page_version_reaper.completed",
        data={"tenant_id": tenant_id, "retention_days": retention_days, "deleted_versions": deleted},
    )
    return {"deleted_versions": deleted, "retention_days": retention_days}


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


async def handle_sleep_time_memory_recovery(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Requeue settled conversations that still have unclaimed maintenance work.

    ES-291 left this handler inert because a scan ordered by conversation age
    has no way to tell pending work from work that is complete or was never
    enrolled. Selection is now driven by durable progress: a conversation is
    offered only when it holds an enrolled row that ``claim_maintenance`` would
    still accept, so an un-enrolled or already-complete conversation cannot
    consume a scan slot, and a claimed operation is left to reconciliation
    rather than stolen. One statement per tick, capped at ``scan_limit`` rows
    regardless of tenant size.
    """
    from config.settings import AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED
    from framework.memory.maintenance_progress import select_pending_maintenance
    from framework.memory.sleep_time import CREATION_DELAY_SECONDS, schedule_memory_creation, sleep_time_enabled

    if not AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED or not sleep_time_enabled(tenant_id):
        return {"scheduled": 0}

    scan_limit = _resolve_positive_int_config(config, "scan_limit", SLEEP_TIME_RECOVERY_SCAN_LIMIT)
    pending = await select_pending_maintenance(settle_delay_seconds=CREATION_DELAY_SECONDS, limit=scan_limit)
    for conversation in pending:
        schedule_memory_creation(
            conversation.conversation_id,
            conversation.user_id,
            tenant_id,
            conversation.agent_id,
        )
    logger.info(
        f"sleep_time_memory_recovery scheduled {len(pending)} pending conversation(s) for tenant {tenant_id}",
        event="sleep_time.recovery_scan",
        data={"tenant_id": tenant_id, "scheduled": len(pending), "scan_limit": scan_limit},
    )
    return {"scheduled": len(pending)}


async def handle_sleep_time_maintenance_reconciliation(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Resolve interrupted maintenance claims from recorded provider evidence.

    This is deliberately independent of the two ES-290 spend switches: it makes
    no provider call, it can only release a claim proven never to have
    dispatched, and it can only complete an interval whose provider call is
    shown to have settled. Its own switch still defaults to false so claim
    repair is enabled as a reviewed rollout step.
    """
    from config.settings import AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED
    from framework.memory.maintenance_progress import MaintenanceReconciliation, reconcile_maintenance_claims

    if not AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED:
        return MaintenanceReconciliation().to_result()
    report = await reconcile_maintenance_claims(
        tenant_id,
        batch_limit=_positive_job_int(config, "batch_limit", 100),
        completion_limit=_positive_job_int(config, "completion_limit", 25),
    )
    logger.info(
        "Sleep-time maintenance claim reconciliation completed",
        event="sleep_time.maintenance_reconciliation_completed",
        data={"tenant_id": tenant_id, **report.to_result()},
    )
    return report.to_result()


def register_all_handlers() -> None:
    from framework.conversation_topics.runner import run as run_conversation_topics

    register_job_handler("conversation_topics", run_conversation_topics)
    from framework.workers.funder_recovery_worker import register_funder_handlers

    register_funder_handlers()
    extension_jobs = _extension_scheduled_jobs()
    from framework.billing.usage_summary import handle_usage_summary_daily

    register_job_handler("usage_summary_daily", handle_usage_summary_daily)
    register_job_handler("kb_processing_reaper", handle_kb_processing_reaper)
    register_job_handler("kb_creation_recovery", handle_kb_creation_recovery)
    register_job_handler("system_kb_reindex", handle_system_kb_reindex)
    register_job_handler("sleep_time_memory_recovery", handle_sleep_time_memory_recovery)
    register_job_handler("llm_request_snapshot_reaper", handle_llm_request_snapshot_reaper)
    register_job_handler("agent_lab_trace_phase_reaper", handle_agent_lab_trace_phase_reaper)
    register_job_handler("runtime_scope_policy_snapshot_reaper", handle_runtime_scope_policy_snapshot_reaper)
    register_job_handler("wiki_page_version_reaper", handle_wiki_page_version_reaper)
    register_job_handler("sleep_time_maintenance_reconciliation", handle_sleep_time_maintenance_reconciliation)
    for job in extension_jobs:
        register_job_handler(job.job_type, job.handler)
