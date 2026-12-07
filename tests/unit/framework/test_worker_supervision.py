"""The supervised worker framework: restarts, per-tenant timeouts, failure backoff and bounded lanes (ASYNC-3)."""

import asyncio
from contextlib import suppress

import pytest

from framework.database.connection import get_current_tenant
from framework.workers import supervision
from framework.workers.supervision import PerTenantPoller, run_per_tenant_poller, supervise

_real_sleep = asyncio.sleep


async def _stop_after_passes(monkeypatch, passes: int) -> list[float]:
    """Patch the poller's sleep so the loop ends after ``passes`` passes; returns the recorded sleeps."""
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= passes:
            raise asyncio.CancelledError
        await _real_sleep(0)

    monkeypatch.setattr(supervision.asyncio, "sleep", sleep)
    return sleeps


async def test_supervise_restarts_a_crashed_loop_until_cancelled(monkeypatch):
    runs = 0
    third_run = asyncio.Event()

    async def flaky() -> None:
        nonlocal runs
        runs += 1
        if runs == 3:
            third_run.set()
            await asyncio.Future()
        raise RuntimeError("boom")

    monkeypatch.setattr(supervision, "_backoff", lambda *_args, **_kwargs: 0)
    task = supervise("test.flaky", flaky)
    await asyncio.wait_for(third_run.wait(), timeout=2)
    record = next(loop for loop in supervision.supervised_tasks() if loop.name == "test.flaky")
    assert (record.restarts, record.last_error_type) == (2, "RuntimeError")
    assert supervision.is_supervised(task)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_poller_binds_each_tenant_and_drains_while_productive(monkeypatch):
    sleeps = await _stop_after_passes(monkeypatch, 2)
    seen: list[tuple[str, str | None]] = []

    async def poll(tenant: str) -> int:
        seen.append((tenant, get_current_tenant()))
        return 1 if len(seen) <= 2 else 0

    spec = PerTenantPoller(
        name="test.drain",
        poll=poll,
        interval_seconds=7,
        tenant_timeout_seconds=1,
        concurrency=2,
        drain_while_productive=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await run_per_tenant_poller(spec, lambda: ["b", "a"])
    assert seen == [("a", "a"), ("b", "b"), ("a", "a"), ("b", "b")]
    assert sleeps == [0, 7]


async def test_slow_tenant_times_out_and_backs_off_without_stalling_others(monkeypatch):
    await _stop_after_passes(monkeypatch, 3)
    polled: list[str] = []

    async def poll(tenant: str) -> None:
        polled.append(tenant)
        if tenant == "slow":
            await asyncio.Future()

    spec = PerTenantPoller(
        name="test.slow",
        poll=poll,
        interval_seconds=0,
        tenant_timeout_seconds=0.05,
        concurrency=1,
        bind_tenant_context=False,
    )
    with pytest.raises(asyncio.CancelledError):
        await run_per_tenant_poller(spec, lambda: ["fast", "slow"])
    # The slow tenant times out once, then sits out its backoff window; the fast tenant runs every pass.
    assert polled == ["fast", "slow", "fast", "fast"]


async def test_lanes_bound_concurrent_tenant_polls(monkeypatch):
    await _stop_after_passes(monkeypatch, 1)
    active = peak = 0

    async def poll(_tenant: str) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await _real_sleep(0)
        active -= 1

    spec = PerTenantPoller(
        name="test.lanes",
        poll=poll,
        interval_seconds=0,
        tenant_timeout_seconds=1,
        concurrency=3,
        bind_tenant_context=False,
    )
    with pytest.raises(asyncio.CancelledError):
        await run_per_tenant_poller(spec, lambda: [f"t{i}" for i in range(10)])
    assert peak == 3
