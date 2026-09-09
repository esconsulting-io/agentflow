"""Dedicated bounded scheduled lane; never claims reporting or generic outbox."""

import asyncio
from collections.abc import Callable, Collection
from contextvars import ContextVar
from typing import Any

from framework.budget.funder_authority import FunderRedisAuthority
from framework.budget.funder_delivery import deliver_funder_events, recover_funder_reservations
from framework.database.connection import get_async_session
from framework.logging.enhanced_logger import get_logger
from framework.workers.scheduled_job_worker import poll_tenant, register_job_handler

logger = get_logger()
TENANT_CONCURRENCY = 2
_authority: ContextVar[FunderRedisAuthority] = ContextVar("funder_recovery_authority")


async def _recover(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    count = await recover_funder_reservations(get_async_session, tenant_id=tenant_id)
    return {"unknown_retained": count}


async def _deliver(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    count = await deliver_funder_events(get_async_session, _authority.get(), tenant_id=tenant_id)
    return {"delivered": count}


def register_funder_handlers() -> None:
    """Stable registrations; pool ownership remains in the worker task context."""
    register_job_handler("funder_reservation_recovery", _recover)
    register_job_handler("funder_settlement_delivery", _deliver)


async def run_funder_recovery_worker(redis_url: str, tenant_names: Callable[[], Collection[str]]) -> None:
    """No provider calls, authority initialization, or automatic rebuilds.

    At most two tenant polls and two DB sessions run concurrently. Each delivery
    batch has a twenty-second I/O budget. Existing scheduled execution leases and
    per-event claims allow multiple worker replicas without duplicate effects.
    """
    while True:
        try:
            async with FunderRedisAuthority.connect(redis_url, max_connections=TENANT_CONCURRENCY) as authority:
                register_funder_handlers()
                _authority.set(authority)
                while True:
                    # Chunk tasks, not merely a semaphore over every known tenant.
                    names = sorted(tenant_names())
                    for start in range(0, len(names), TENANT_CONCURRENCY):

                        async def poll(name: str) -> None:
                            try:
                                await asyncio.wait_for(poll_tenant(name, funder_recovery=True), timeout=50)
                            except Exception:
                                logger.error("Funder recovery tenant poll failed", data={"tenant": name}, exc_info=True)

                        await asyncio.gather(*(poll(name) for name in names[start : start + TENANT_CONCURRENCY]))
                    await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Funder recovery Redis authority unavailable; no fallback", exc_info=True)
            await asyncio.sleep(30)
