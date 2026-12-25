"""Pooling policy AgentFlow owns on top of SugarBun warm workers: keys, caps, queuing, idle TTL, grants."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.tools.sandbox import sugarbun_pool
from agentflow_core.tools.sandbox.sugarbun_pool import (
    SugarbunPoolLimits,
    SugarbunToolError,
    SugarbunToolTimeout,
    SugarbunWorkerPool,
)
from agentflow_core.tools.sandbox.sugarbun_sdk import toolkit_bundle_source


class _SugarbunError(Exception):
    pass


class _LimitError(_SugarbunError):
    pass


_FAKE_SUGARBUN = SimpleNamespace(SugarbunError=_SugarbunError, LimitError=_LimitError)


@dataclass
class _Bundle:
    hash: str


class _FakeWorker:
    def __init__(self, ident: int, gate: asyncio.Event | None) -> None:
        self.ident = ident
        self.alive = True
        self.loaded: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.killed = False
        self._gate = gate
        self.fail_with: Exception | None = None

    async def load(self, bundle: _Bundle) -> str:
        self.loaded.append(bundle.hash)
        return bundle.hash

    async def call(self, export: str, args: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append({"export": export, "args": args, **kwargs})
        if self._gate is not None:
            await self._gate.wait()
        if self.fail_with is not None:
            self.alive = False
            raise self.fail_with
        return SimpleNamespace(value={"worker": self.ident, "export": export})

    async def close(self) -> None:
        self.alive = False
        self.closed = True

    async def kill(self) -> None:
        self.alive = False
        self.killed = True
        self.fail_with = _SugarbunError("error: the worker is gone; spawn a new one")
        if self._gate is not None:
            self._gate.set()


class _Spawner:
    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.workers: list[_FakeWorker] = []
        self.gate = gate

    async def __call__(self, _limits: SugarbunPoolLimits) -> _FakeWorker:
        worker = _FakeWorker(len(self.workers), self.gate)
        self.workers.append(worker)
        return worker


def _limits(**overrides: Any) -> SugarbunPoolLimits:
    values = {
        "max_workers": 4,
        "max_workers_per_key": 2,
        "idle_ttl_seconds": 300.0,
        "evict_interval_seconds": 3600.0,
        "memory_mb": 128,
        "max_body_mb": 1,
        "max_result_bytes": 1024 * 1024,
    }
    return SugarbunPoolLimits(**{**values, **overrides})


@pytest.fixture(autouse=True)
def _fake_sugarbun(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sugarbun", _FAKE_SUGARBUN)


async def _closed_workers_settled() -> None:
    await asyncio.gather(*sugarbun_pool._CLOSING.get())


async def _invoke(pool: SugarbunWorkerPool, *, tenant: str = "t1", bundle: str = "b1", **kwargs: Any) -> Any:
    return await pool.invoke(
        tenant_id=tenant,
        bundle=_Bundle(bundle),
        export_name=kwargs.pop("export_name", "add"),
        args=kwargs.pop("args", {"a": 1}),
        time_limit=kwargs.pop("timeout", 5.0),
        host_call=None,
    )


async def test_sequential_calls_reuse_one_warm_worker_per_tenant_and_bundle() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    try:
        assert await _invoke(pool) == {"worker": 0, "export": "add"}
        assert await _invoke(pool, export_name="other") == {"worker": 0, "export": "other"}
        assert await _invoke(pool, tenant="t2") == {"worker": 1, "export": "add"}
        assert await _invoke(pool, bundle="b2") == {"worker": 2, "export": "add"}
        assert [worker.loaded for worker in spawner.workers] == [["b1"], ["b1"], ["b2"]]
        assert pool.worker_count == 3
    finally:
        await pool.shutdown()


async def test_every_call_grants_no_network_environment_files_or_certificates() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    keys = ("allow_net", "allow_private_net", "allow_private_hosts", "allow_env", "allow_read", "ca_certs")
    try:
        await _invoke(pool)
        await _invoke(pool, export_name="other")
        grants = [{key: call[key] for key in keys} for call in spawner.workers[0].calls]
        # Tool HTTP goes through the host's http.request; the worker itself never gets a network grant.
        empty = {key: [] for key in keys} | {"allow_private_net": False}
        assert grants == [empty, empty]
    finally:
        await pool.shutdown()


async def test_calls_beyond_the_per_toolkit_cap_queue_until_a_worker_is_released() -> None:
    gate = asyncio.Event()
    spawner = _Spawner(gate)
    pool = SugarbunWorkerPool(_limits(max_workers_per_key=2), spawn_worker=spawner)
    calls: list[asyncio.Task[Any]] = []
    try:
        calls = [asyncio.create_task(_invoke(pool)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert len(spawner.workers) == 2
        assert sum(len(worker.calls) for worker in spawner.workers) == 2
        gate.set()
        results = await asyncio.gather(*calls)
        assert len(results) == 3
        assert {result["worker"] for result in results} <= {0, 1}
        assert len(spawner.workers) == 2
    finally:
        gate.set()
        await asyncio.gather(*calls, return_exceptions=True)
        await pool.shutdown()


async def test_a_queued_call_times_out_at_its_own_deadline() -> None:
    gate = asyncio.Event()
    spawner = _Spawner(gate)
    pool = SugarbunWorkerPool(_limits(max_workers_per_key=1), spawn_worker=spawner)
    try:
        holder = asyncio.create_task(_invoke(pool))
        await asyncio.sleep(0.01)
        with pytest.raises(SugarbunToolTimeout):
            await asyncio.wait_for(_invoke(pool, timeout=0.05), timeout=2.0)
        gate.set()
        assert (await holder)["worker"] == 0
    finally:
        gate.set()
        await pool.shutdown()


async def test_a_full_pool_evicts_the_least_recently_used_idle_worker_of_another_toolkit() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(max_workers=2), spawn_worker=spawner)
    try:
        await _invoke(pool, bundle="b1")
        await _invoke(pool, bundle="b2")
        await _invoke(pool, bundle="b3")
        await _closed_workers_settled()
        assert pool.worker_count == 2
        assert spawner.workers[0].closed is True
        assert [worker.closed for worker in spawner.workers[1:]] == [False, False]
    finally:
        await pool.shutdown()


async def test_a_worker_killed_by_its_call_is_replaced_not_reused() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    try:
        await _invoke(pool)
        spawner.workers[0].fail_with = _LimitError("error: the run hit its wall-clock limit and was killed")
        with pytest.raises(SugarbunToolTimeout):
            await _invoke(pool)
        assert pool.worker_count == 0
        assert (await _invoke(pool))["worker"] == 1
    finally:
        await pool.shutdown()


async def test_guest_errors_surface_the_first_line_without_the_error_prefix_or_stack() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    try:
        await _invoke(pool)
        spawner.workers[0].fail_with = _SugarbunError("error: TypeError: bad thing\n    at boom (toolkit.ts:24:36)")
        with pytest.raises(SugarbunToolError) as raised:
            await _invoke(pool)
        assert str(raised.value) == "TypeError: bad thing"
    finally:
        await pool.shutdown()


async def test_idle_workers_past_the_ttl_are_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(idle_ttl_seconds=10.0), spawn_worker=spawner)
    clock = [1000.0]
    monkeypatch.setattr(sugarbun_pool.time, "monotonic", lambda: clock[0])
    try:
        await _invoke(pool)
        clock[0] += 5.0
        assert await pool.evict_idle_workers() == 0
        clock[0] += 6.0
        assert await pool.evict_idle_workers() == 1
        await _closed_workers_settled()
        assert pool.worker_count == 0
        assert spawner.workers[0].closed is True
    finally:
        await pool.shutdown()


async def test_shutdown_closes_idle_workers_and_refuses_new_calls() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    await _invoke(pool)
    await pool.shutdown()
    assert spawner.workers[0].closed is True
    assert pool.worker_count == 0
    assert pool._counts == {}
    with pytest.raises(SugarbunToolError, match="shutting down"):
        await _invoke(pool)


async def test_a_bundle_the_worker_cannot_load_closes_the_worker_and_frees_its_slot() -> None:
    spawner = _Spawner()
    pool = SugarbunWorkerPool(_limits(max_workers=1, max_workers_per_key=1), spawn_worker=spawner)

    async def refuse(bundle: _Bundle) -> str:
        raise _SugarbunError(f"error: cannot load {bundle.hash}")

    original_spawn = spawner.__call__

    async def spawn_refusing(limits: SugarbunPoolLimits) -> _FakeWorker:
        worker = await original_spawn(limits)
        if len(spawner.workers) == 1:
            worker.load = refuse  # type: ignore[method-assign]
        return worker

    pool._spawn_worker = spawn_refusing
    with pytest.raises(_SugarbunError, match="cannot load b1"):
        await _invoke(pool)
    await _closed_workers_settled()

    assert spawner.workers[0].closed is True
    assert pool.worker_count == 0
    assert (await _invoke(pool))["worker"] == 1
    await pool.shutdown()


async def test_shutdown_kills_a_worker_that_is_still_in_a_call() -> None:
    gate = asyncio.Event()
    spawner = _Spawner(gate)
    pool = SugarbunWorkerPool(_limits(), spawn_worker=spawner)
    call = asyncio.create_task(_invoke(pool))
    while not (spawner.workers and spawner.workers[0].calls):
        await asyncio.sleep(0)

    await pool.shutdown()

    with pytest.raises(SugarbunToolError, match="the worker is gone"):
        await call
    await _closed_workers_settled()
    assert spawner.workers[0].killed is True
    assert pool.worker_count == 0


async def test_concurrent_requests_for_one_source_bundle_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    bundled: list[str] = []

    async def bundle_source_async(source: str, **_kwargs: Any) -> _Bundle:
        bundled.append(source)
        started.set()
        await release.wait()
        return _Bundle(f"hash-{len(bundled)}")

    monkeypatch.setitem(
        sys.modules, "sugarbun", SimpleNamespace(**vars(_FAKE_SUGARBUN), bundle_source_async=bundle_source_async)
    )
    monkeypatch.setattr(sugarbun_pool, "agentflow_sandbox_virtual_modules", lambda: {})
    cache = sugarbun_pool.SugarbunBundleCache()

    first = asyncio.create_task(cache.bundle("export function f() {}", name="toolkit.ts"))
    await started.wait()
    queued = [asyncio.create_task(cache.bundle("export function f() {}", name="toolkit.ts")) for _ in range(3)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, *queued)
    later = await cache.bundle("export function f() {}", name="toolkit.ts")

    assert bundled == [toolkit_bundle_source("export function f() {}")]
    assert {result.hash for result in [*results, later]} == {"hash-1"}
    assert cache._locks == {}


@pytest.mark.parametrize("outcome", ["failure", "cancellation"])
async def test_a_bundle_that_fails_or_is_cancelled_leaves_no_lock_behind(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    started = asyncio.Event()

    async def bundle_source_async(source: str, **_kwargs: Any) -> _Bundle:
        started.set()
        if outcome == "failure":
            raise _SugarbunError("error: cannot bundle")
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setitem(
        sys.modules, "sugarbun", SimpleNamespace(**vars(_FAKE_SUGARBUN), bundle_source_async=bundle_source_async)
    )
    monkeypatch.setattr(sugarbun_pool, "agentflow_sandbox_virtual_modules", lambda: {})
    cache = sugarbun_pool.SugarbunBundleCache()

    task = asyncio.create_task(cache.bundle("export function f() {}", name="toolkit.ts"))
    await started.wait()
    if outcome == "cancellation":
        task.cancel()
    with pytest.raises(_SugarbunError if outcome == "failure" else asyncio.CancelledError):
        await task

    assert cache._locks == {}
    assert cache._entries == {}


@pytest.mark.parametrize("slow_step", ["spawn", "load"])
async def test_worker_start_counts_against_the_call_deadline(slow_step: str) -> None:
    proceed = asyncio.Event()
    spawner = _Spawner()

    async def spawn(limits: SugarbunPoolLimits) -> _FakeWorker:
        if slow_step == "spawn":
            await proceed.wait()
        worker = await spawner(limits)
        if slow_step == "load":

            async def slow_load(bundle: _Bundle) -> str:
                await proceed.wait()
                return bundle.hash

            worker.load = slow_load  # type: ignore[method-assign]
        return worker

    pool = SugarbunWorkerPool(_limits(max_workers=1, max_workers_per_key=1), spawn_worker=spawn)
    with pytest.raises(SugarbunToolTimeout):
        await _invoke(pool, timeout=0.05)
    proceed.set()
    while not spawner.workers or (
        slow_step == "spawn" and not sugarbun_pool._CLOSING.get() and not spawner.workers[0].closed
    ):
        await asyncio.sleep(0)
    await _closed_workers_settled()

    assert spawner.workers[0].closed is True
    assert spawner.workers[0].calls == []
    assert pool.worker_count == 0
    await pool.shutdown()


async def test_a_missing_sugarbun_install_is_a_configuration_result(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.tools.sandbox.host_bridge import SandboxHostBridge, SandboxHostContext
    from agentflow_core.tools.sandbox.sugarbun_executor import execute_sugarbun_export

    monkeypatch.setitem(sys.modules, "sugarbun", None)
    result = await execute_sugarbun_export(
        tenant_id="t1",
        source="export function add(a) { return a; }",
        source_name="toolkit.ts",
        export_name="add",
        args={"a": 1},
        param_names=["a"],
        time_limit=5.0,
        host_bridge=SandboxHostBridge(SandboxHostContext(tool_name="add", tenant_id="t1")),
    )

    assert result.success is False
    assert result.error_type == "CONFIGURATION_ERROR"
    assert result.error is not None and result.error.startswith("The SugarBun sandbox is unavailable")
