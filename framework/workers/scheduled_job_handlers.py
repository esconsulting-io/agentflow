# pyright: reportArgumentType=false
"""
Handlers for scheduled job types.

Each handler receives (tenant_id, config_json) and returns
an optional result dict. Registered via register_job_handler.
"""

from __future__ import annotations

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

    account_ids = config.get("account_ids") or []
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
            except (ValueError, TypeError, RuntimeError) as e:
                logger.warning(f"account_summary_refresh failed for {account_id}: {e}")
                results.append({"account_id": account_id, "status": "error", "error": str(e)})

    return {"processed": len(results), "results": results}


async def handle_account_news_refresh(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    from tools.research.account_research.company_news import company_news

    logger.info(f"Running account_news_refresh for tenant {tenant_id}")

    account_ids = config.get("account_ids") or []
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

    account_ids = config.get("account_ids") or []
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


async def _get_stranded_website_kb_ids(threshold_seconds: int) -> list[str]:
    """Fetch website KB ids stuck in queued/processing past the staleness threshold.

    ``updated_at`` auto-bumps on every status write, so it is a reliable clock for
    "no progress since". No ``tenant_id`` filter is needed: AgentFlow is
    database-per-tenant, ``get_async_session`` resolves the current tenant's own
    database from the tenant context the worker enters in ``poll_tenant``, and the
    ``knowledge_bases`` table has no ``tenant_id`` column. This matches the
    established KB-load pattern (``load_knowledge_base`` filters only id/is_active).
    """
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT id FROM knowledge_bases "
                "WHERE is_active = true "
                "AND config->'source_config'->'website'->>'processing_status' IN ('queued', 'processing') "
                "AND updated_at < now() - (:threshold * interval '1 second')"
            ),
            {"threshold": threshold_seconds},
        )
        return [str(row[0]) for row in result.fetchall()]


async def handle_kb_processing_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    """Fail website KBs stranded in queued/processing after a worker restart mid-crawl."""
    from framework.knowledge.kb_lookup import load_knowledge_base
    from framework.knowledge.kb_persistence import save_website_processing_status_best_effort

    threshold_seconds = _resolve_kb_stale_threshold_seconds(config)
    logger.info(f"Running kb_processing_reaper for tenant {tenant_id} (threshold {threshold_seconds}s)")

    stranded_kb_ids = await _get_stranded_website_kb_ids(threshold_seconds)
    if not stranded_kb_ids:
        return {"reaped": 0, "results": []}

    fail_message = f"ingestion did not complete; marked failed by reaper after stale threshold ({threshold_seconds}s)"
    results = []
    for kb_id in stranded_kb_ids:
        kb = await load_knowledge_base(kb_id)
        if kb is None:
            logger.warning(f"kb_processing_reaper could not load stranded KB {kb_id} (tenant {tenant_id})")
            results.append({"kb_id": kb_id, "status": "not_found"})
            continue
        saved = await save_website_processing_status_best_effort(kb, "failed", fail_message)
        results.append({"kb_id": kb_id, "status": "failed" if saved else "save_failed"})

    reaped = sum(1 for r in results if r["status"] == "failed")
    logger.info(f"kb_processing_reaper marked {reaped} stranded website KB(s) failed for tenant {tenant_id}")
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
    register_job_handler("account_summary_refresh", handle_account_summary_refresh)
    register_job_handler("account_news_refresh", handle_account_news_refresh)
    register_job_handler("recommendation_generation", handle_recommendation_generation)
    register_job_handler("kb_processing_reaper", handle_kb_processing_reaper)
    register_job_handler("kb_creation_recovery", handle_kb_creation_recovery)
    register_job_handler("llm_request_snapshot_reaper", handle_llm_request_snapshot_reaper)
    register_job_handler("agent_lab_trace_phase_reaper", handle_agent_lab_trace_phase_reaper)
