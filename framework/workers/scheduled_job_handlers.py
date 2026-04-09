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
from framework.logging.enhanced_logger import get_logger
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

ACCOUNT_BATCH_SIZE = 50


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

    logger.info("Running account_summary_refresh for tenant %s", tenant_id)

    account_ids = config.get("account_ids") or []
    if not account_ids:
        account_ids = await _get_active_account_ids(config.get("batch_size", ACCOUNT_BATCH_SIZE))

    if not account_ids:
        logger.info("No accounts found for summary refresh (tenant %s)", tenant_id)
        return {"processed": 0, "results": []}

    results = []
    for account_id in account_ids:
        try:
            await account_summary(account_id=account_id, force_refresh=True)
            results.append({"account_id": account_id, "status": "ok"})
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning("account_summary_refresh failed for %s: %s", account_id, e)
            results.append({"account_id": account_id, "status": "error", "error": str(e)})

    return {"processed": len(results), "results": results}


async def handle_account_news_refresh(tenant_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    from tools.research.account_research.company_news import company_news

    logger.info("Running account_news_refresh for tenant %s", tenant_id)

    account_ids = config.get("account_ids") or []
    if not account_ids:
        account_ids = await _get_active_account_ids(config.get("batch_size", ACCOUNT_BATCH_SIZE))

    if not account_ids:
        logger.info("No accounts found for news refresh (tenant %s)", tenant_id)
        return {"processed": 0, "results": []}

    results = []
    for account_id in account_ids:
        try:
            await company_news(account_id=account_id)
            results.append({"account_id": account_id, "status": "ok"})
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning("account_news_refresh failed for %s: %s", account_id, e)
            results.append({"account_id": account_id, "status": "error", "error": str(e)})

    return {"processed": len(results), "results": results}


def register_all_handlers() -> None:
    register_job_handler("account_summary_refresh", handle_account_summary_refresh)
    register_job_handler("account_news_refresh", handle_account_news_refresh)
