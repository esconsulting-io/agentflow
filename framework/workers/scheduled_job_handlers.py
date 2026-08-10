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
)
from framework.database.connection import get_async_session
from framework.exceptions import ToolError
from framework.extensions.contributions import (
    ExtensionContributionError,
    ExtensionScheduledJobContribution,
    extension_contribution_registry,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import main_agent_usage_attribution
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

ACCOUNT_BATCH_SIZE = 50

# Recommendation generation is freshness-gated (force_refresh=False), so re-running
# an already-fresh account is a cheap no-op. That lets the recommendation job cover
# a much wider account set than the summary/news refreshers (which always
# regenerate) without inflating steady-state cost — only stale accounts incur an
# LLM call on any given day.
RECOMMENDATION_BATCH_SIZE = 200

# The warehouse records endpoint (`_list_records_impl`) caps a single page at 100,
# so wider enumerations (RECOMMENDATION_BATCH_SIZE) page through in 100s.
_RECORDS_PAGE_LIMIT = 100

# Canonical per-tenant scheduled jobs. Seeded into each tenant's ``scheduled_jobs``
# table during tenant bootstrap (idempotent, one row per (tenant, job_type)).
# ``schedule`` is a standard 5-field cron expression evaluated in ``timezone``.
DEFAULT_SCHEDULED_JOBS: tuple[dict[str, Any], ...] = (
    {"job_type": "account_summary_refresh", "schedule": "0 6 * * *", "timezone": "UTC"},
    {"job_type": "account_news_refresh", "schedule": "0 7 * * *", "timezone": "UTC"},
    {"job_type": "recommendation_generation", "schedule": "0 8 * * *", "timezone": "UTC"},
    {"job_type": "kb_processing_reaper", "schedule": "*/10 * * * *", "timezone": "UTC"},
    {"job_type": "kb_creation_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "llm_request_snapshot_reaper", "schedule": "30 3 * * *", "timezone": "UTC"},
    {"job_type": "agent_lab_trace_phase_reaper", "schedule": "45 3 * * *", "timezone": "UTC"},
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


def _resolve_batch_size(config: dict[str, Any], default: int = ACCOUNT_BATCH_SIZE) -> int:
    """Resolve the account batch size from job config.

    Honors a configured ``batch_size`` whenever it is a positive int; falls back
    to ``default`` only when the key is genuinely unset (absent or null). A
    non-positive or non-int value is invalid config, so reject it.
    """
    batch_size = config.get("batch_size")
    if batch_size is None:
        return default
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
    return batch_size


def _resolve_account_ids(config: dict[str, Any]) -> list[str]:
    """Validate an explicitly configured account batch without repairing it.

    Missing, null, and empty lists preserve the existing enumerate-active-accounts
    behavior. Any other shape is invalid; treating a falsey scalar as "not set"
    can accidentally broaden one malformed job into a tenant-wide refresh.
    """
    account_ids = config.get("account_ids")
    if account_ids is None:
        return []
    if not isinstance(account_ids, list):
        raise ValueError("account_ids must be a list of exact non-empty strings")

    resolved: list[str] = []
    seen: set[str] = set()
    for index, account_id in enumerate(account_ids):
        if not isinstance(account_id, str) or not account_id or account_id != account_id.strip():
            raise ValueError(f"account_ids[{index}] must be an exact non-empty string")
        if account_id in seen:
            raise ValueError(f"account_ids must not contain duplicates: {account_id!r}")
        seen.add(account_id)
        resolved.append(account_id)
    return resolved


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


async def _get_active_account_ids(limit: int = ACCOUNT_BATCH_SIZE) -> list[str]:
    """Fetch CRM account IDs from the warehouse, ordered by most recently updated.

    Accounts live in the warehouse and are read through the same GraphQL records
    path the per-account tools (``account_summary``/``company_news``/
    ``account_recommendations``) already use — there is no local ``accounts``
    table in the tenant database.

    The records endpoint caps a single page at ``_RECORDS_PAGE_LIMIT``, but the
    recommendation job enumerates a wider set (``RECOMMENDATION_BATCH_SIZE``), so
    page through until we have ``limit`` ids or the warehouse is exhausted.
    """
    from tools.records.search import _list_records_impl

    account_ids: list[str] = []
    offset = 0
    while len(account_ids) < limit:
        page_size = min(_RECORDS_PAGE_LIMIT, limit - len(account_ids))
        result = await _list_records_impl(
            "accounts",
            query=None,
            rep_ids=None,
            field_filters=None,
            sort_field="updatedAt",
            sort_field_kind=None,
            sort_order="desc",
            limit=page_size,
            offset=offset,
            tool_name="account_batch_enumeration",
        )
        records = result["records"]
        account_ids.extend(account_id for record in records if (account_id := record.get("id")))
        offset += len(records)
        # A short page means the warehouse is exhausted. Terminate on that rather
        # than `has_more`, which is only populated when the response carries a
        # numeric `total` — so relying on it would under-enumerate a full page.
        if len(records) < page_size:
            break
    return account_ids


async def handle_account_summary_refresh(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    from tools.research.account_research.account_summary import account_summary

    logger.info(f"Running account_summary_refresh for tenant {tenant_id}")

    account_ids = _resolve_account_ids(config)
    if not account_ids:
        account_ids = await _get_active_account_ids(_resolve_batch_size(config))

    if not account_ids:
        logger.info(f"No accounts found for summary refresh (tenant {tenant_id})")
        return {"processed": 0, "results": []}

    results = []
    with main_agent_usage_attribution():
        for account_id in account_ids:
            try:
                await account_summary(account_id=account_id, force_refresh=True)
                results.append({"account_id": account_id, "status": "ok"})
            except ToolError as e:
                logger.warning(f"account_summary_refresh failed for {account_id}: {e}")
                results.append({"account_id": account_id, "status": "error", "error": str(e)})

    failed = sum(1 for row in results if row.get("status") == "error")
    if failed and failed == len(results):
        raise RuntimeError(f"account_summary_refresh failed for all {failed} accounts (tenant {tenant_id})")

    return {"processed": len(results), "failed": failed, "results": results}


async def handle_account_news_refresh(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    from tools.research.account_research.company_news import company_news

    logger.info(f"Running account_news_refresh for tenant {tenant_id}")

    account_ids = _resolve_account_ids(config)
    if not account_ids:
        account_ids = await _get_active_account_ids(_resolve_batch_size(config))

    if not account_ids:
        logger.info(f"No accounts found for news refresh (tenant {tenant_id})")
        return {"processed": 0, "results": []}

    results = []
    with main_agent_usage_attribution():
        for account_id in account_ids:
            try:
                await company_news(account_id=account_id)
                results.append({"account_id": account_id, "status": "ok"})
            except (ValueError, TypeError, RuntimeError) as e:
                logger.warning(f"account_news_refresh failed for {account_id}: {e}")
                results.append({"account_id": account_id, "status": "error", "error": str(e)})

    return {"processed": len(results), "results": results}


async def handle_recommendation_generation(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    from tools.research.account_research.account_recommendations import generate_recommendations_for_account

    logger.info(f"Running recommendation_generation for tenant {tenant_id}")

    account_ids = _resolve_account_ids(config)
    if not account_ids:
        account_ids = await _get_active_account_ids(_resolve_batch_size(config, default=RECOMMENDATION_BATCH_SIZE))

    if not account_ids:
        logger.info(f"No accounts found for recommendation generation (tenant {tenant_id})")
        return {"processed": 0, "results": []}

    results = []
    failed = 0
    with main_agent_usage_attribution():
        for account_id in account_ids:
            try:
                # Freshness-gated: accounts whose recommendations are still within
                # the cache window short-circuit without an LLM call, so the daily
                # cron only pays to regenerate stale accounts.
                await generate_recommendations_for_account(account_id, force_refresh=False)
                results.append({"account_id": account_id, "status": "ok"})
            except (ToolError, ValueError, TypeError, RuntimeError) as e:
                failed += 1
                logger.warning(f"recommendation_generation failed for {account_id}: {e}")
                results.append({"account_id": account_id, "status": "error", "error": str(e)})

    if failed and failed == len(results):
        # Every account failed — surface as a job failure so the scheduled-job
        # runner records the error instead of marking the run successful.
        raise RuntimeError(f"recommendation_generation failed for all {failed} accounts (tenant {tenant_id})")

    processed = len(results)
    logger.info(
        f"recommendation_generation complete for tenant {tenant_id}: "
        f"processed {processed}, succeeded {processed - failed}, failed {failed}"
    )
    return {"processed": processed, "failed": failed, "results": results}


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


def register_all_handlers() -> None:
    extension_jobs = _extension_scheduled_jobs()
    register_job_handler("account_summary_refresh", handle_account_summary_refresh)
    register_job_handler("account_news_refresh", handle_account_news_refresh)
    register_job_handler("recommendation_generation", handle_recommendation_generation)
    register_job_handler("kb_processing_reaper", handle_kb_processing_reaper)
    register_job_handler("kb_creation_recovery", handle_kb_creation_recovery)
    register_job_handler("llm_request_snapshot_reaper", handle_llm_request_snapshot_reaper)
    register_job_handler("agent_lab_trace_phase_reaper", handle_agent_lab_trace_phase_reaper)
    for job in extension_jobs:
        register_job_handler(job.job_type, job.handler)
