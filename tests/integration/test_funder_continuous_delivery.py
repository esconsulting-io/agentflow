"""The deployed financial worker must drain beyond one cron batch during recovery."""

import asyncio
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_current_tenant
from agentflow_core.workers import funder_recovery_worker as worker
from tests.integration.test_funder_recovery import enroll, record, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_settlements_drain_while_scheduled_reconciliation_is_blocked(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        for _ in range(205):
            await record(await enroll(sessions, authority, fence, context))
        scheduled_started = asyncio.Event()
        delivery_finished = asyncio.Event()
        scheduled_cancelled = asyncio.Event()
        delivered = 0
        real_delivery = worker.deliver_funder_events

        async def scheduled_poll(tenant_id, **kwargs):
            assert tenant_id == "budget-disposable"
            assert kwargs == {"lane": worker.ScheduledJobLane.FUNDER_RECOVERY}
            scheduled_started.set()
            try:
                await asyncio.Future()
            finally:
                scheduled_cancelled.set()

        async def observed_delivery(*args, tenant_id, **kwargs):
            nonlocal delivered
            assert get_current_tenant() == tenant_id == "budget-disposable"
            count = await real_delivery(*args, tenant_id=tenant_id, **kwargs)
            delivered += count
            if delivered == 205:
                delivery_finished.set()
            return count

        @asynccontextmanager
        async def connected(*args, **kwargs):
            yield authority

        monkeypatch.setattr(worker.FunderRedisAuthority, "connect", connected)
        monkeypatch.setattr(worker, "get_async_session", sessions)
        monkeypatch.setattr(worker, "poll_tenant", scheduled_poll)

        async def projection_wait(*_args):
            await asyncio.Future()

        monkeypatch.setattr(worker, "run_financial_projection_worker", projection_wait)
        # recovery_stack has already initialized the real human Redis baseline.
        monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
        monkeypatch.setattr(worker, "reconcile_run_counters", AsyncMock(return_value=True))
        monkeypatch.setattr(worker, "deliver_funder_events", observed_delivery)
        task = asyncio.create_task(worker.run_funder_recovery_worker("redis://unused", lambda: ["budget-disposable"]))
        try:
            await asyncio.wait_for(scheduled_started.wait(), timeout=5)
            await asyncio.wait_for(delivery_finished.wait(), timeout=5)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert scheduled_cancelled.is_set()
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM funder_delivery_events WHERE delivered_generation IS NULL")
                )
                == 0
            )
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("51.25"), 0, 0)
