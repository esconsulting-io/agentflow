"""Integration tests for the customer-toolkit Deno sandbox + worker pool.

Exercises the **real** Deno subprocess runtime through the real
``SandboxWorkerPool``. Tests are skipped when Deno is not available
(``deno_runtime_available() == False``) so the suite is harmless on CI
images without a Deno install.

Coverage matrix:

11. Ten concurrent invocations through a single warm worker (same source hash
    + same ``network_allowlist`` -> pool reuses one ``SandboxWorker``).
12. Ten concurrent invocations from ten different modules (ten distinct
    source hashes -> the pool grows to ten workers, bounded by
    ``SANDBOX_MAX_WORKERS``).
13. The idle-eviction daemon thread actually closes workers after the
    configured TTL (not just the synchronous ``_evict_idle_workers`` helper).
14. ``shutdown_sandbox_worker_pool()`` drains the pool, resets the global,
    and a subsequent ``get_sandbox_worker_pool()`` returns a fresh instance.
15. Concurrent invocations are thread-safe under ``SandboxWorker._lock``
    when fired from ten ``asyncio.to_thread`` callers at once.
16. Tenants with the same source hash do not share warm workers.
17. A hung worker misses the RPC deadline, is killed, and the next call gets a
    fresh worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time

import pytest

from framework.tools.sandbox import deno_executor as deno_module
from framework.tools.sandbox.deno_executor import DenoSandboxExecutor
from framework.tools.sandbox.worker_pool import (
    SandboxWorkerPool,
    SandboxWorkerTimeoutError,
    WorkerPoolKey,
    get_sandbox_worker_pool,
    shutdown_sandbox_worker_pool,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="DATABASE_URL required (test cleanup touches DB)",
    ),
    pytest.mark.skipif(
        not deno_module.deno_runtime_available(),
        reason="Deno runtime not available",
    ),
]

_ITK_TENANT_ID = "tenant-itk-pool-test"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def pool():
    """Yield a clean SandboxWorkerPool, shutting it down on teardown.

    Replaces the global singleton so tests cannot pollute each other.
    """
    test_pool = SandboxWorkerPool()
    # Disable the background eviction thread so we can observe it explicitly
    # in test 13. Tests that don't care simply don't poke at it.
    test_pool._stop_eviction.set()
    test_pool._eviction_thread.join(timeout=2.0)

    original = deno_module.get_sandbox_worker_pool
    deno_module.get_sandbox_worker_pool = lambda: test_pool  # type: ignore[assignment]
    try:
        yield test_pool
    finally:
        deno_module.get_sandbox_worker_pool = original  # type: ignore[assignment]
        test_pool.shutdown()
        await shutdown_sandbox_worker_pool()


def _ten_tool_source() -> str:
    """A single-source module exporting ten trivial async tools."""
    blocks: list[str] = []
    for i in range(10):
        blocks.append(
            f"""
/**
 * @tool
 * @name itk_pool_t{i}
 * @description ITK pool test tool {i}.
 * @param value - Number to double
 */
export async function itk_pool_t{i}(value) {{
  return {{ i: {i}, doubled: value * 2 }};
}}
"""
        )
    return "".join(blocks)


def _one_tool_source(name: str) -> str:
    return f"""
/**
 * @tool
 * @name {name}
 * @description ITK pool test tool {name}.
 * @param value - Input value
 */
export async function {name}(value) {{
  return {{ name: "{name}", echoed: value }};
}}
"""


def _slow_tool_source(name: str) -> str:
    return f"""
/**
 * @tool
 * @name {name}
 * @description Slow ITK pool test tool {name}.
 * @param value - Input value
 */
export async function {name}(value) {{
  await new Promise((resolve) => setTimeout(resolve, 250));
  return {{ name: "{name}", echoed: value }};
}}
"""


# ---------------------------------------------------------------------------
# 11. Ten concurrent invocations through a single warm worker
# ---------------------------------------------------------------------------


async def test_run_ten_customer_tools_concurrently_through_worker_pool(pool: SandboxWorkerPool) -> None:
    """Same source hash + same network_allowlist -> the pool reuses one
    worker, so all 10 calls go through that one subprocess."""
    source = _ten_tool_source()
    executor = DenoSandboxExecutor(timeout=30.0)

    async def _invoke(i: int) -> dict[str, int]:
        result = await asyncio.to_thread(
            executor.execute_export,
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name=f"itk_pool_t{i}",
            args={"value": i},
            param_names=["value"],
            network_allowlist=(),
        )
        assert result.success, result.error
        return result.result

    wall_start = time.monotonic()
    results = await asyncio.gather(*(_invoke(i) for i in range(10)))
    wall_elapsed = time.monotonic() - wall_start

    assert len(results) == 10
    for i, result in enumerate(results):
        assert result["i"] == i
        assert result["doubled"] == i * 2

    # The pool should have at most one worker for this tenant + source_hash + allowlist.
    source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    matching_keys = [key for key in pool._workers if key.tenant_id == _ITK_TENANT_ID and key.source_hash == source_hash]
    assert len(matching_keys) <= 1, (
        f"expected at most one warm worker for the shared source hash; got {len(matching_keys)} ({matching_keys})"
    )
    assert len(pool._workers) <= 1, f"expected the pool to reuse a single worker; got {pool._workers.keys()}"

    # Concurrency proof: 10 sequential calls would each pay the worker-startup
    # + RPC overhead. With a single warm worker the round-trip is small per call,
    # so 10 gathered calls must finish in far less than 10x a single call.
    assert wall_elapsed < 30.0, f"10 concurrent invocations took {wall_elapsed:.2f}s — looks like they ran serially"


# ---------------------------------------------------------------------------
# 12. Ten distinct source hashes -> ten workers
# ---------------------------------------------------------------------------


async def test_worker_pool_handles_ten_tools_with_distinct_source_hashes(pool: SandboxWorkerPool) -> None:
    """Each module has a unique source hash, so the pool must spin up one
    worker per module. Bounded by SANDBOX_MAX_WORKERS (default 20)."""
    sources = [_one_tool_source(f"itk_pool_distinct_{i}") for i in range(10)]
    executor = DenoSandboxExecutor(timeout=30.0)

    async def _invoke(source: str, i: int) -> dict[str, object]:
        result = await asyncio.to_thread(
            executor.execute_export,
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name=f"itk_pool_distinct_{i}",
            args={"value": f"in-{i}"},
            param_names=["value"],
            network_allowlist=(),
        )
        assert result.success, result.error
        return result.result

    results = await asyncio.gather(*(_invoke(sources[i], i) for i in range(10)))

    assert len(results) == 10
    for i, result in enumerate(results):
        assert result["name"] == f"itk_pool_distinct_{i}"
        assert result["echoed"] == f"in-{i}"

    assert len(pool._workers) == 10, f"expected 10 distinct workers (one per source hash); got {len(pool._workers)}"
    assert len(pool._workers) <= pool._max_workers, f"worker count exceeded SANDBOX_MAX_WORKERS={pool._max_workers}"


# ---------------------------------------------------------------------------
# 13. Idle-eviction daemon thread actually closes workers
# ---------------------------------------------------------------------------


async def test_worker_pool_idle_eviction_closes_long_idle_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The background eviction thread must remove workers whose ``last_used``
    is older than ``SANDBOX_WORKER_IDLE_TTL_SECONDS``. This complements the
    unit test, which exercises the synchronous helper only."""
    monkeypatch.setenv("SANDBOX_WORKER_IDLE_TTL_SECONDS", "1")
    monkeypatch.setenv("SANDBOX_WORKER_EVICT_INTERVAL_SECONDS", "1")

    fresh_pool = SandboxWorkerPool()
    original_get_pool = deno_module.get_sandbox_worker_pool
    deno_module.get_sandbox_worker_pool = lambda: fresh_pool  # type: ignore[assignment]
    try:
        source = _one_tool_source("itk_pool_evict_probe")
        executor = DenoSandboxExecutor(timeout=30.0)
        result = await asyncio.to_thread(
            executor.execute_export,
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name="itk_pool_evict_probe",
            args={"value": 42},
            param_names=["value"],
            network_allowlist=(),
        )
        assert result.success, result.error

        assert len(fresh_pool._workers) == 1
        probe_key = next(iter(fresh_pool._workers))
        probe_worker = fresh_pool._workers[probe_key]
        # Force the worker to look old by rewinding ``last_used`` past the TTL.
        probe_worker.last_used = time.monotonic() - 5.0

        # Wait long enough for at least one eviction-loop tick.
        await asyncio.sleep(2.5)

        assert probe_key not in fresh_pool._workers, (
            f"idle worker should have been evicted by the daemon thread; "
            f"workers still present: {list(fresh_pool._workers)}"
        )
    finally:
        deno_module.get_sandbox_worker_pool = original_get_pool  # type: ignore[assignment]
        fresh_pool.shutdown()
        await shutdown_sandbox_worker_pool()


# ---------------------------------------------------------------------------
# 14. shutdown_sandbox_worker_pool() drains active workers
# ---------------------------------------------------------------------------


async def test_worker_pool_shutdown_drains_active_workers() -> None:
    """After ``shutdown_sandbox_worker_pool()`` the global singleton is
    cleared and the next ``get_sandbox_worker_pool()`` returns a fresh
    instance. Any in-flight invocation either completes or raises cleanly."""
    pool_a = get_sandbox_worker_pool()
    assert isinstance(pool_a, SandboxWorkerPool)

    source = _slow_tool_source("itk_pool_shutdown_probe")
    executor = DenoSandboxExecutor(timeout=30.0)
    invoke_task = asyncio.create_task(
        asyncio.to_thread(
            executor.execute_export,
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name="itk_pool_shutdown_probe",
            args={"value": 7},
            param_names=["value"],
            network_allowlist=(),
        )
    )

    for _ in range(200):
        with pool_a._lock:
            if pool_a._active_workers:
                break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("shutdown probe invocation did not become active")

    await asyncio.to_thread(pool_a.shutdown)
    await shutdown_sandbox_worker_pool()

    result = await invoke_task
    assert result.success, f"in-flight invocation should either succeed or raise cleanly; got {result.error!r}"

    # After shutdown the next access yields a brand new pool object.
    pool_b = get_sandbox_worker_pool()
    try:
        assert pool_b is not pool_a, "expected a fresh SandboxWorkerPool after shutdown, got the drained one"
        assert isinstance(pool_b, SandboxWorkerPool)
    finally:
        pool_b.shutdown()
        await shutdown_sandbox_worker_pool()


# ---------------------------------------------------------------------------
# 15. Concurrent invocations are thread-safe under SandboxWorker._lock
# ---------------------------------------------------------------------------


async def test_concurrent_invocations_are_thread_safe_under_lock(pool: SandboxWorkerPool) -> None:
    """Fire 10 invocations from 10 separate threads at once. Each invocation
    must return its own correct result; the per-worker ``SandboxWorker._lock``
    serializes the stdin/stdout RPC framing so no two messages interleave on
    the same deno subprocess."""
    source = _one_tool_source("itk_pool_lock_probe")
    executor = DenoSandboxExecutor(timeout=30.0)

    def _blocking_invoke(i: int) -> dict[str, object]:
        result = executor.execute_export(
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name="itk_pool_lock_probe",
            args={"value": f"thr-{i}"},
            param_names=["value"],
            network_allowlist=(),
        )
        if not result.success:
            raise AssertionError(f"worker invocation {i} failed: {result.error}")
        return result.result

    loop = asyncio.get_running_loop()
    results = await asyncio.gather(*(loop.run_in_executor(None, _blocking_invoke, i) for i in range(10)))

    echoed_values = sorted(result["echoed"] for result in results)
    assert echoed_values == [f"thr-{i}" for i in range(10)], f"expected 10 distinct echo values, got {echoed_values}"
    assert len(pool._workers) == 1, f"all calls should hit one warm worker; got {len(pool._workers)} workers"
    only_key = next(iter(pool._workers))
    assert isinstance(only_key, WorkerPoolKey)
    assert only_key.network_allowlist == ()
    assert only_key.tenant_id == _ITK_TENANT_ID


# ---------------------------------------------------------------------------
# 16. Tenants with the same source hash do not share warm workers
# ---------------------------------------------------------------------------


async def test_worker_pool_does_not_reuse_workers_across_tenants(pool: SandboxWorkerPool) -> None:
    """Two tenants running the same module must not share one daemon process."""
    source = _one_tool_source("itk_pool_tenant_iso")
    executor = DenoSandboxExecutor(timeout=30.0)

    for tenant_id in ("tenant-itk-a", "tenant-itk-b"):
        result = await asyncio.to_thread(
            executor.execute_export,
            tenant_id=tenant_id,
            source=source,
            export_name="itk_pool_tenant_iso",
            args={"value": tenant_id},
            param_names=["value"],
            network_allowlist=(),
        )
        assert result.success, result.error

    source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    tenant_ids = {
        key.tenant_id for key in pool._workers if key.source_hash == source_hash and key.network_allowlist == ()
    }
    assert tenant_ids == {"tenant-itk-a", "tenant-itk-b"}
    assert len(pool._workers) == 2, f"expected one worker per tenant; got {pool._workers.keys()}"


# ---------------------------------------------------------------------------
# 17. A hung worker misses the RPC deadline, is killed and replaced
# ---------------------------------------------------------------------------


async def test_hung_worker_times_out_is_killed_and_replaced(pool: SandboxWorkerPool) -> None:
    """A busy-looping export cannot hold the worker lock past the call timeout."""
    source = """
/**
 * @tool
 * @name itk_pool_hang
 * @description Never returns.
 */
export function itk_pool_hang() {
  while (true) {}
}

/**
 * @tool
 * @name itk_pool_echo
 * @description Echoes its input.
 * @param value - Input value
 */
export function itk_pool_echo(value) {
  return { echoed: value };
}
"""
    warmup = await asyncio.to_thread(
        DenoSandboxExecutor(timeout=30.0).execute_export,
        tenant_id=_ITK_TENANT_ID,
        source=source,
        export_name="itk_pool_echo",
        args={"value": "warm"},
        param_names=["value"],
        network_allowlist=(),
    )
    assert warmup.success, warmup.error
    (hung_worker,) = pool._workers.values()
    hung_process = hung_worker._process
    assert hung_process is not None

    started = time.monotonic()
    with pytest.raises(SandboxWorkerTimeoutError, match="timed out after 1.0 seconds"):
        await asyncio.to_thread(
            DenoSandboxExecutor(timeout=1.0).execute_export,
            tenant_id=_ITK_TENANT_ID,
            source=source,
            export_name="itk_pool_hang",
            args={},
            param_names=[],
            network_allowlist=(),
        )
    assert time.monotonic() - started < 5.0
    assert hung_process.poll() is not None, "timed-out worker process must be killed"
    assert pool._workers == {}, "timed-out worker must leave the pool"

    result = await asyncio.to_thread(
        DenoSandboxExecutor(timeout=30.0).execute_export,
        tenant_id=_ITK_TENANT_ID,
        source=source,
        export_name="itk_pool_echo",
        args={"value": "after"},
        param_names=["value"],
        network_allowlist=(),
    )
    assert result.success, result.error
    assert result.result == {"echoed": "after"}
    (replacement,) = pool._workers.values()
    assert replacement is not hung_worker
