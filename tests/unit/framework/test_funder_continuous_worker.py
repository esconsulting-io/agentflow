"""One tenant's failure cannot prevent another tenant's settlement delivery."""

import asyncio
from contextlib import asynccontextmanager, suppress
from unittest.mock import AsyncMock

import pytest

from agentflow_core.database.connection import get_current_tenant, tenant_context
from agentflow_core.workers import funder_recovery_worker as worker, outbox_worker


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["settlement", "projection"])
async def test_idle_financial_lane_bounds_sweeps_across_twelve_tenants(monkeypatch, lane):
    tenants = [f"tenant-{i:02d}" for i in range(12)]
    visited = []
    sleep_intervals = []

    async def sleep(seconds):
        sleep_intervals.append(seconds)
        if len(sleep_intervals) == 2:
            raise asyncio.CancelledError

    def poll(tenant):
        visited.append(tenant)
        return int(len(visited) == 1)

    async def project(tenant, *, queue):
        assert queue is outbox_worker.OutboxQueue.FINANCIAL_PROJECTIONS
        return poll(tenant)

    async def deliver(_sessions, _authority, *, tenant_id):
        assert get_current_tenant() == tenant_id
        return poll(tenant_id)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(outbox_worker, "poll_tenant", project)
    monkeypatch.setattr(worker, "deliver_funder_events", deliver)
    monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_run_counters", AsyncMock(return_value=True))
    run_lane = worker._delivery_loop if lane == "settlement" else outbox_worker.run_financial_projection_worker
    token = worker._authority.set(object())
    try:
        with pytest.raises(asyncio.CancelledError):
            await run_lane(lambda: tenants)
    finally:
        worker._authority.reset(token)

    assert visited == tenants * 2
    assert sleep_intervals == [0, 10]


@pytest.mark.asyncio
async def test_delivery_isolates_tenant_failure_and_cancels_owned_work(monkeypatch):
    progressed = asyncio.Event()
    cancelled = asyncio.Event()
    closed = asyncio.Event()
    authority = object()
    failed = []

    @asynccontextmanager
    async def connect(*args, **kwargs):
        try:
            yield authority
        finally:
            closed.set()

    async def delivery(_sessions, observed_authority, *, tenant_id):
        assert observed_authority is authority
        assert get_current_tenant() == tenant_id
        if tenant_id == "a-unavailable":
            failed.append(tenant_id)
            raise ConnectionError("injected isolated database failure")
        assert tenant_id == "b-healthy"
        progressed.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(worker.FunderRedisAuthority, "connect", connect)
    monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_run_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "poll_tenant", AsyncMock())

    async def projection_wait(*_args):
        await asyncio.Future()

    monkeypatch.setattr(worker, "run_financial_projection_worker", projection_wait)
    monkeypatch.setattr(worker, "deliver_funder_events", delivery)
    async with tenant_context("outer-tenant"):
        task = asyncio.create_task(
            worker.run_funder_recovery_worker("redis://unused", lambda: ["b-healthy", "a-unavailable"])
        )
        try:
            await asyncio.wait_for(progressed.wait(), timeout=2)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert get_current_tenant() == "outer-tenant"
    assert failed == ["a-unavailable"]
    assert cancelled.is_set()
    assert closed.is_set()
