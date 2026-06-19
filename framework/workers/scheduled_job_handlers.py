# pyright: reportArgumentType=false
"""
Handlers for scheduled job types.

Each handler receives (tenant_id, config_json) and returns
an optional result dict. Registered via register_job_handler.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from framework.database.connection import get_async_session
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import main_agent_usage_attribution
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

ACCOUNT_BATCH_SIZE = 50

# Canonical per-tenant scheduled jobs. Seeded into each tenant's ``scheduled_jobs``
# table during tenant bootstrap (idempotent, one row per (tenant, job_type)).
# ``schedule`` is a standard 5-field cron expression evaluated in ``timezone``.
DEFAULT_SCHEDULED_JOBS: tuple[dict[str, Any], ...] = (
    {"job_type": "account_summary_refresh", "schedule": "0 6 * * *", "timezone": "UTC"},
    {"job_type": "account_news_refresh", "schedule": "0 7 * * *", "timezone": "UTC"},
    {"job_type": "recommendation_generation", "schedule": "0 8 * * *", "timezone": "UTC"},
)


def _resolve_batch_size(config: dict[str, Any]) -> int:
    """Resolve the account batch size from job config.

    Honors a configured ``batch_size`` whenever it is a positive int; falls back
    to ``ACCOUNT_BATCH_SIZE`` only when the key is genuinely unset (absent or
    null). A non-positive or non-int value is invalid config, so reject it.
    """
    batch_size = config.get("batch_size")
    if batch_size is None:
        return ACCOUNT_BATCH_SIZE
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
    return batch_size


async def _get_active_account_ids(limit: int = ACCOUNT_BATCH_SIZE) -> list[str]:
    """Fetch CRM account IDs from the accounts table, ordered by most recently updated."""
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT account_id FROM accounts "
                "WHERE account_id IS NOT NULL "
                "ORDER BY updated_at DESC NULLS LAST "
                "LIMIT :limit"
            ),
            {"limit": limit},
        )
        return [row[0] for row in result.fetchall()]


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
        account_ids = await _get_active_account_ids(_resolve_batch_size(config))

    if not account_ids:
        logger.info(f"No accounts found for recommendation generation (tenant {tenant_id})")
        return {"processed": 0, "results": []}

    results = []
    failed = 0
    with main_agent_usage_attribution():
        for account_id in account_ids:
            try:
                await generate_recommendations_for_account(account_id)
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


def register_all_handlers() -> None:
    register_job_handler("account_summary_refresh", handle_account_summary_refresh)
    register_job_handler("account_news_refresh", handle_account_news_refresh)
    register_job_handler("recommendation_generation", handle_recommendation_generation)
