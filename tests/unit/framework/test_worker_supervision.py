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


async def test_poller_records_a_heartbeat_on_its_supervised_loop():
    passed = asyncio.Event()

    async def poll(_tenant: str) -> None:
        passed.set()

    spec = PerTenantPoller(
        name="test.heartbeat",
        poll=poll,
        interval_seconds=3600,
        tenant_timeout_seconds=1,
        concurrency=1,
        bind_tenant_context=False,
    )
    task = supervise("test.heartbeat", lambda: run_per_tenant_poller(spec, lambda: ["a"]))
    record = next(loop for loop in supervision.supervised_tasks() if loop.name == "test.heartbeat")
    assert record.last_heartbeat_monotonic is None
    await asyncio.wait_for(passed.wait(), timeout=2)
    for _ in range(50):
        if record.last_heartbeat_monotonic is not None:
            break
        await _real_sleep(0)
    assert record.last_heartbeat_monotonic is not None
    assert record.heartbeat_age_seconds(now=record.last_heartbeat_monotonic) == 0
    await supervision.stop_supervised([task], timeout_seconds=1)
    assert task.cancelled()


def test_heartbeat_outside_a_supervised_loop_is_a_no_op():
    supervision.heartbeat()


async def test_stop_supervised_cancels_every_loop_at_once_under_one_deadline():
    """Each loop only finishes its cleanup once every loop has been cancelled: a one-at-a-time shutdown would hang."""
    loops = 4
    cancelled = 0
    all_cancelled = asyncio.Event()

    async def loop() -> None:
        nonlocal cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled += 1
            if cancelled == loops:
                all_cancelled.set()
            await asyncio.wait_for(all_cancelled.wait(), timeout=1)
            raise

    async def stuck() -> None:
        with suppress(asyncio.CancelledError):
            await asyncio.Future()
        await asyncio.Future()

    tasks = [supervise(f"test.stop.{i}", loop) for i in range(loops)]
    stuck_task = supervise("test.stop.stuck", stuck)
    await _real_sleep(0)
    still_running = await supervision.stop_supervised([*tasks, stuck_task], timeout_seconds=0.2)
    assert all(task.cancelled() for task in tasks)
    assert still_running == ("test.stop.stuck",)
    stuck_task.cancel()
    with suppress(asyncio.CancelledError):
        await stuck_task


def test_report_heartbeats_publishes_ages_and_warns_once_per_stale_episode(monkeypatch):
    gauges: list[tuple[str, float, list[str] | None]] = []
    warnings: list[str] = []

    class Metrics:
        def gauge(self, metric, value, tags=None, *, include_tenant=True):
            gauges.append((metric, value, tags))

    monkeypatch.setattr(supervision.MetricsClient, "get", classmethod(lambda _cls: Metrics()))
    monkeypatch.setattr(
        supervision.logger, "warning", lambda _message, *, event, data: warnings.append(f"{event}:{data['loop']}")
    )
    monkeypatch.setattr(supervision.logger, "info", lambda *_args, **_kwargs: None)
    fresh = supervision.SupervisedLoop(name="test.fresh", started_monotonic=0.0, last_heartbeat_monotonic=990.0)
    stuck = supervision.SupervisedLoop(name="test.stuck", started_monotonic=0.0, interval_seconds=30.0)
    monkeypatch.setattr(supervision, "_loops", {loop.name: loop for loop in (fresh, stuck)})

    assert supervision.report_heartbeats(now=1000.0) == ("test.stuck",)
    assert supervision.report_heartbeats(now=1001.0) == ("test.stuck",)
    assert warnings == ["worker.supervised.heartbeat_stale:test.stuck"]
    assert ("worker.heartbeat_age_seconds", 10.0, ["loop:test.fresh"]) in gauges
    assert ("worker.heartbeat_age_seconds", 1000.0, ["loop:test.stuck"]) in gauges

    stuck.last_heartbeat_monotonic = 1001.0
    assert supervision.report_heartbeats(now=1002.0) == ()
    assert stuck.stale_reported is False


async def test_run_periodic_without_a_timeout_lets_a_step_finish(monkeypatch):
    sleeps = await _stop_after_passes(monkeypatch, 1)
    finished: list[bool] = []

    async def step() -> None:
        await _real_sleep(0.01)
        finished.append(True)

    with pytest.raises(asyncio.CancelledError):
        await supervision.run_periodic("test.untimed", step, interval_seconds=5, timeout_seconds=None)
    assert (finished, sleeps) == ([True], [5])
