"""The Redis client that holds the per-minute LLM rate-limit counters.

Actual spend is read from durable usage state (llm_usage_events plus pending
record_llm_usage outbox rows). This client holds only the rate-limit
counters; it is never a spend ledger.
"""

from __future__ import annotations

from typing import Any

from agentflow_core.budget.escrow import create_budget_redis_client
from agentflow_core.config.settings import (
    AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
    AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS,
    AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS,
    REDIS_URL,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.redis_pool import SharedRedis

logger = get_logger()


def _build_counter_redis() -> Any:
    """One loop's rate-limit counter client, or None when Redis is unset or the client cannot be made."""
    if not REDIS_URL:
        return None
    try:
        client = create_budget_redis_client(
            REDIS_URL,
            max_connections=AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
            pool_wait_seconds=AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS / 1000,
            socket_timeout_seconds=AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS / 1000,
        )
    except Exception:  # noqa: BLE001 - callers decide whether Redis is required
        logger.warning(
            "LLM shared counter Redis unavailable",
            event="llm.counter_redis.unavailable",
            exc_info=True,
        )
        return None
    logger.info(f"Budget enforcement: Redis-backed ({REDIS_URL.split('@')[-1]})")
    return client


# Rate-limit counter clients, one per event loop (``redis.asyncio`` clients are loop-bound).
counter_clients = SharedRedis(build=_build_counter_redis)


def get_llm_counter_redis() -> Any:
    """The running loop's counter client, created on first use; ``None`` when ``REDIS_URL`` is unset or unusable."""
    return counter_clients.get_nowait()


async def close_llm_counter_redis() -> None:
    """Close the running loop's rate-limit counter client."""
    await counter_clients.close()
