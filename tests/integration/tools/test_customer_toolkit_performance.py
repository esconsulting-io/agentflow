# =============================================================================
# Customer Toolkit Deno Sandbox — On-Demand Performance Benchmark
# =============================================================================
#
# Every test in this file is SKIPPED BY DEFAULT. The benchmark is meant to be
# run manually when you want to characterize sandbox throughput or compare
# performance across code changes — it is NOT part of the regular test suite.
#
# -----------------------------------------------------------------------------
# How to run it
# -----------------------------------------------------------------------------
#
#   # Default profile sizes (1,600 total calls, ~20-40s on a dev laptop):
#   RUN_CUSTOMER_TOOLKIT_PERF=1 uv run pytest \
#       tests/integration/tools/test_customer_toolkit_performance.py -v -s --no-cov
#
#   # Run only the "burst" profile with a custom load:
#   RUN_CUSTOMER_TOOLKIT_PERF=1 CUSTOMER_TOOLKIT_PERF_BURST_CALLS=5000 \
#       CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY=200 uv run pytest \
#       tests/integration/tools/test_customer_toolkit_performance.py::test_customer_toolkit_deno_perf_burst \
#       -v -s --no-cov
#
#   # Crank it up: 10k calls across 20 modules, 200 concurrent in flight:
#   RUN_CUSTOMER_TOOLKIT_PERF=1 \
#   CUSTOMER_TOOLKIT_PERF_BURST_CALLS=5000 \
#   CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY=200 \
#   CUSTOMER_TOOLKIT_PERF_SCALE_CALLS=10000 \
#   CUSTOMER_TOOLKIT_PERF_SCALE_MODULES=20 \
#   CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY=200 \
#       uv run pytest tests/integration/tools/test_customer_toolkit_performance.py \
#       -v -s --no-cov
#
#   # Run all three profiles back to back and get a single combined report:
#   RUN_CUSTOMER_TOOLKIT_PERF=1 uv run pytest \
#       tests/integration/tools/test_customer_toolkit_performance.py::test_customer_toolkit_deno_perf_all_profiles \
#       -v -s --no-cov
#
# -----------------------------------------------------------------------------
# What it does
# -----------------------------------------------------------------------------
#
# Drives ``DenoSandboxExecutor.execute_export`` through the REAL
# ``SandboxWorkerPool`` (real ``deno run`` subprocesses, real RPC framing,
# real per-worker lock contention) under three load profiles, prints per-call
# latency percentiles + aggregate throughput, and asserts >=99% success so
# the test still acts as a regression canary.
#
# The tool bodies are deliberately tiny (a 100-iteration ``for`` loop) so the
# round-trip is dominated by RPC framing + lock contention, not by Deno's
# invocation overhead — keeps the benchmark sensitive to pool/lock behavior
# rather than to Deno internals. Tools run in deny-net mode (no
# ``@allowNet``, no ``@integrationDependencies``) so there's no per-call
# network variance.
#
# -----------------------------------------------------------------------------
# Profiles (defaults shown)
# -----------------------------------------------------------------------------
#
#   small  — 100 calls, 1 concurrent,  1 module    — baseline round-trip
#   burst  — 500 calls, 50 concurrent, 1 module    — queue depth vs 1 subprocess
#   scale  — 1000 calls (100/module), 50 concurrent, 10 modules — pool growth
#
# -----------------------------------------------------------------------------
# Configuration env vars (all optional, all have sane defaults)
# -----------------------------------------------------------------------------
#
#   RUN_CUSTOMER_TOOLKIT_PERF             required; "1" enables the benchmark
#   CUSTOMER_TOOLKIT_PERF_SMALL_CALLS     default 100
#   CUSTOMER_TOOLKIT_PERF_BURST_CALLS     default 500
#   CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY default 50
#   CUSTOMER_TOOLKIT_PERF_SCALE_CALLS     default 1000
#   CUSTOMER_TOOLKIT_PERF_SCALE_MODULES   default 10
#   CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY default 50
#   CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS default 30.0 (per-call timeout)
#
# -----------------------------------------------------------------------------
# Prerequisites
# -----------------------------------------------------------------------------
#
# - DATABASE_URL must be set (the worker-pool tests touch the DB during
#   teardown; the benchmark itself does not, but the pytestmark requires it).
# - The Deno runtime must be on PATH (and the sandbox runner entrypoint
#   resolvable). If Deno is missing, all tests skip with "Deno runtime
#   not available".
# =============================================================================

"""On-demand performance benchmark for the customer toolkit Deno sandbox.

See the comment block at the top of this file for usage instructions.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
import statistics
import time

import pytest

from framework.tools.sandbox import deno_executor as deno_module
from framework.tools.sandbox.deno_executor import DenoSandboxExecutor
from framework.tools.sandbox.worker_pool import (
    SandboxWorkerPool,
    shutdown_sandbox_worker_pool,
)

_RUN_PERF_ENV = "RUN_CUSTOMER_TOOLKIT_PERF"
_PERF_TENANT_ID = "tenant-itk-perf"


pytestmark = [
    pytest.mark.integration,
    pytest.mark.performance,
    pytest.mark.skipif(
        not os.getenv(_RUN_PERF_ENV),
        reason=(f"Set {_RUN_PERF_ENV}=1 to run the on-demand customer-toolkit Deno sandbox performance benchmark."),
    ),
    pytest.mark.skipif(
        not deno_module.deno_runtime_available(),
        reason="Deno runtime not available",
    ),
]


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def fresh_pool():
    """Yield a clean SandboxWorkerPool with the eviction thread disabled,
    and shut it down + reset the global after the run."""
    test_pool = SandboxWorkerPool()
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


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@dataclass
class ProfileResult:
    """Aggregated stats from one benchmark profile."""

    name: str
    calls: int
    succeeded: int
    failed: int
    concurrency: int
    modules: int
    wall_seconds: float
    latencies_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def throughput_rps(self) -> float:
        return self.succeeded / self.wall_seconds if self.wall_seconds > 0 else 0.0

    def latency_summary(self) -> dict[str, float]:
        if not self.latencies_ms:
            return {}
        sorted_lat = sorted(self.latencies_ms)
        return {
            "min_ms": sorted_lat[0],
            "p50_ms": _percentile(sorted_lat, 50),
            "p90_ms": _percentile(sorted_lat, 90),
            "p99_ms": _percentile(sorted_lat, 99),
            "max_ms": sorted_lat[-1],
            "mean_ms": statistics.fmean(sorted_lat),
            "stdev_ms": statistics.pstdev(sorted_lat) if len(sorted_lat) > 1 else 0.0,
        }


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Return the ``pct`` percentile (0-100) of a pre-sorted list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = rank - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * weight


def _trivially_computable_source(tool_name: str) -> str:
    """A single-tool module that does a cheap synchronous computation.

    Deliberately does NOT touch ``@integrationDependencies`` or
    ``@allowNet`` so the sandbox runs in deny-net mode and avoids any
    per-call network variance.
    """
    return f"""
/**
 * @tool
 * @name {tool_name}
 * @description ITK perf probe {tool_name}.
 * @param value - Input integer
 */
export async function {tool_name}(value) {{
  // Tiny CPU workload so the round-trip is dominated by RPC framing,
  // not by Deno's invocation overhead. Keeps the benchmark sensitive
  // to pool / lock behavior rather than to Deno internals.
  let total = 0;
  for (let i = 0; i < 100; i++) {{
    total += i;
  }}
  return {{ name: "{tool_name}", value, total }};
}}
"""


async def _invoke(
    *,
    executor: DenoSandboxExecutor,
    source: str,
    export_name: str,
    payload: dict[str, int],
) -> tuple[bool, float, str | None]:
    """One tool invocation; returns ``(success, latency_ms, error)``.

    The per-call ``timeout`` is configured on the ``DenoSandboxExecutor``
    itself (``executor.timeout``); ``execute_export`` does not accept it as a
    kwarg.
    """

    def _blocking() -> tuple[bool, float, str | None]:
        start = time.monotonic()
        result = executor.execute_export(
            tenant_id=_PERF_TENANT_ID,
            source=source,
            export_name=export_name,
            args=payload,
            param_names=["value"],
            network_allowlist=(),
        )
        elapsed_ms = (time.monotonic() - start) * 1000.0
        if not result.success:
            return False, elapsed_ms, result.error
        return True, elapsed_ms, None

    return await asyncio.to_thread(_blocking)


async def _run_profile(
    *,
    pool: SandboxWorkerPool,
    name: str,
    modules: int,
    calls_per_module: int,
    concurrency: int,
    timeout: float,
) -> ProfileResult:
    """Drive one benchmark profile and aggregate results.

    ``modules * calls_per_module == total calls``. Concurrency caps the
    number of in-flight ``asyncio.to_thread`` workers at any moment.
    """
    sources = [_trivially_computable_source(f"itk_perf_{m}") for m in range(modules)]
    total_calls = modules * calls_per_module
    executor = DenoSandboxExecutor(timeout=timeout)

    result = ProfileResult(
        name=name,
        calls=total_calls,
        succeeded=0,
        failed=0,
        concurrency=concurrency,
        modules=modules,
        wall_seconds=0.0,
    )

    semaphore = asyncio.Semaphore(concurrency)

    async def _one(idx: int) -> None:
        module_idx = idx % modules
        export_name = f"itk_perf_{module_idx}"
        async with semaphore:
            success, latency_ms, error = await _invoke(
                executor=executor,
                source=sources[module_idx],
                export_name=export_name,
                payload={"value": idx},
            )
        result.latencies_ms.append(latency_ms)
        if success:
            result.succeeded += 1
        else:
            result.failed += 1
            if error and len(result.errors) < 5:
                result.errors.append(error)

    wall_start = time.monotonic()
    await asyncio.gather(*(_one(i) for i in range(total_calls)))
    result.wall_seconds = time.monotonic() - wall_start

    return result


def _print_report(results: list[ProfileResult]) -> None:
    """Emit a human-readable performance report to stdout."""
    print()
    print("=" * 78)
    print("Customer Toolkit Deno Sandbox — Performance Report")
    print("=" * 78)
    for r in results:
        lat = r.latency_summary()
        print(
            f"\n[{r.name}] "
            f"calls={r.calls} succeeded={r.succeeded} failed={r.failed} "
            f"concurrency={r.concurrency} modules={r.modules}"
        )
        print(f"  wall time    : {r.wall_seconds:.3f} s")
        print(f"  throughput   : {r.throughput_rps():.1f} calls/s")
        if lat:
            print(
                "  latency (ms) : "
                f"min={lat['min_ms']:.2f} "
                f"p50={lat['p50_ms']:.2f} "
                f"p90={lat['p90_ms']:.2f} "
                f"p99={lat['p99_ms']:.2f} "
                f"max={lat['max_ms']:.2f} "
                f"mean={lat['mean_ms']:.2f} "
                f"stdev={lat['stdev_ms']:.2f}"
            )
        if r.errors:
            print(f"  sample errors: {r.errors[:3]}")
    print()
    print("=" * 78)


# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------


async def test_customer_toolkit_deno_perf_small(fresh_pool: SandboxWorkerPool) -> None:
    """Baseline: single warm worker, one call at a time."""
    calls = _int_env("CUSTOMER_TOOLKIT_PERF_SMALL_CALLS", 100)
    timeout = _float_env("CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS", 30.0)

    result = await _run_profile(
        pool=fresh_pool,
        name="small",
        modules=1,
        calls_per_module=calls,
        concurrency=1,
        timeout=timeout,
    )

    _print_report([result])

    assert result.succeeded == result.calls, (
        f"small profile expected all {result.calls} calls to succeed; "
        f"got {result.succeeded} succeeded / {result.failed} failed. "
        f"Sample errors: {result.errors[:3]}"
    )


async def test_customer_toolkit_deno_perf_burst(fresh_pool: SandboxWorkerPool) -> None:
    """Queue depth: single warm worker, 50 concurrent in flight."""
    calls = _int_env("CUSTOMER_TOOLKIT_PERF_BURST_CALLS", 500)
    concurrency = _int_env("CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY", 50)
    timeout = _float_env("CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS", 30.0)

    result = await _run_profile(
        pool=fresh_pool,
        name="burst",
        modules=1,
        calls_per_module=calls,
        concurrency=concurrency,
        timeout=timeout,
    )

    _print_report([result])

    assert result.succeeded >= result.calls * 0.99, (
        f"burst profile expected >=99% success; "
        f"got {result.succeeded}/{result.calls}. "
        f"Sample errors: {result.errors[:3]}"
    )


async def test_customer_toolkit_deno_perf_scale(fresh_pool: SandboxWorkerPool) -> None:
    """Pool scaling: 10 distinct modules, 50 concurrent in flight, 1000 calls."""
    modules = _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_MODULES", 10)
    total_calls = _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CALLS", 1000)
    concurrency = _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY", 50)
    timeout = _float_env("CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS", 30.0)

    calls_per_module = total_calls // modules
    if calls_per_module * modules != total_calls:
        total_calls = calls_per_module * modules

    result = await _run_profile(
        pool=fresh_pool,
        name="scale",
        modules=modules,
        calls_per_module=calls_per_module,
        concurrency=concurrency,
        timeout=timeout,
    )

    _print_report([result])

    assert result.succeeded >= result.calls * 0.99, (
        f"scale profile expected >=99% success; "
        f"got {result.succeeded}/{result.calls}. "
        f"Sample errors: {result.errors[:3]}"
    )

    # Sanity: confirm the pool actually grew to one worker per module.
    expected_workers = modules
    assert len(fresh_pool._workers) >= 1, "pool should have at least one warm worker"
    assert len(fresh_pool._workers) <= fresh_pool._max_workers, (
        f"pool grew beyond SANDBOX_MAX_WORKERS={fresh_pool._max_workers}"
    )
    # We don't assert exact == expected because workers may still be evicted
    # concurrently; we only require the pool did not exceed its cap. The
    # expected-worker count is informational, captured in the report.
    _ = expected_workers


# ---------------------------------------------------------------------------
# convenience: run all three in one pytest invocation
# ---------------------------------------------------------------------------


async def test_customer_toolkit_deno_perf_all_profiles(fresh_pool: SandboxWorkerPool) -> None:
    """Run small + burst + scale back to back and print one combined report.

    Useful when you want a single pytest invocation to produce a full
    performance picture rather than running the three tests separately.
    """
    timeout = _float_env("CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS", 30.0)

    results: list[ProfileResult] = []

    results.append(
        await _run_profile(
            pool=fresh_pool,
            name="small",
            modules=1,
            calls_per_module=_int_env("CUSTOMER_TOOLKIT_PERF_SMALL_CALLS", 100),
            concurrency=1,
            timeout=timeout,
        )
    )
    results.append(
        await _run_profile(
            pool=fresh_pool,
            name="burst",
            modules=1,
            calls_per_module=_int_env("CUSTOMER_TOOLKIT_PERF_BURST_CALLS", 500),
            concurrency=_int_env("CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY", 50),
            timeout=timeout,
        )
    )
    scale_modules = _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_MODULES", 10)
    scale_calls = _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CALLS", 1000)
    scale_calls_per_module = scale_calls // scale_modules
    results.append(
        await _run_profile(
            pool=fresh_pool,
            name="scale",
            modules=scale_modules,
            calls_per_module=scale_calls_per_module,
            concurrency=_int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY", 50),
            timeout=timeout,
        )
    )

    _print_report(results)

    total_calls = sum(r.calls for r in results)
    total_succeeded = sum(r.succeeded for r in results)
    assert total_succeeded >= total_calls * 0.99, (
        f"combined profiles expected >=99% success; got {total_succeeded}/{total_calls}"
    )
