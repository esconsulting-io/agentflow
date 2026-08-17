#!/usr/bin/env python3
"""Benchmark the real customer-toolkit Deno worker pool outside pytest.

Prerequisite: ``deno`` must be available on PATH. Profile sizes can be changed
with the CUSTOMER_TOOLKIT_PERF_* environment variables documented in
``scripts/manual/README.md``.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import os
import statistics
import time
from unittest.mock import patch

from framework.tools.sandbox import deno_executor as deno_module
from framework.tools.sandbox.deno_executor import DenoSandboxExecutor
from framework.tools.sandbox.worker_pool import SandboxWorkerPool, shutdown_sandbox_worker_pool

_TENANT_ID = "tenant-manual-customer-toolkit-perf"


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw and raw.strip() else default


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw and raw.strip() else default


@dataclass
class ProfileResult:
    name: str
    calls: int
    concurrency: int
    modules: int
    wall_seconds: float = 0.0
    succeeded: int = 0
    failed: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def throughput_rps(self) -> float:
        return self.succeeded / self.wall_seconds if self.wall_seconds else 0.0


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    rank = (percentile / 100.0) * (len(values) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (rank - lower)


def _source(tool_name: str) -> str:
    return f"""
/**
 * @tool
 * @name {tool_name}
 * @description Manual performance probe.
 * @param value - Input integer
 */
export async function {tool_name}(value) {{
  let total = 0;
  for (let i = 0; i < 100; i++) total += i;
  return {{ name: "{tool_name}", value, total }};
}}
"""


async def _invoke(executor: DenoSandboxExecutor, source: str, export_name: str, value: int) -> tuple[bool, float, str]:
    def run() -> tuple[bool, float, str]:
        started = time.monotonic()
        result = executor.execute_export(
            tenant_id=_TENANT_ID,
            source=source,
            export_name=export_name,
            args={"value": value},
            param_names=["value"],
            network_allowlist=(),
        )
        return result.success, (time.monotonic() - started) * 1000.0, result.error or ""

    return await asyncio.to_thread(run)


async def _run_profile(*, name: str, modules: int, calls: int, concurrency: int) -> ProfileResult:
    calls_per_module = calls // modules
    calls = calls_per_module * modules
    timeout = _float_env("CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS", 30.0)
    sources = [_source(f"manual_perf_{index}") for index in range(modules)]
    executor = DenoSandboxExecutor(timeout=timeout)
    result = ProfileResult(name=name, calls=calls, concurrency=concurrency, modules=modules)
    semaphore = asyncio.Semaphore(concurrency)

    async def one(index: int) -> None:
        module_index = index % modules
        async with semaphore:
            success, latency_ms, error = await _invoke(
                executor,
                sources[module_index],
                f"manual_perf_{module_index}",
                index,
            )
        result.latencies_ms.append(latency_ms)
        if success:
            result.succeeded += 1
        else:
            result.failed += 1
            if error and len(result.errors) < 5:
                result.errors.append(error)

    started = time.monotonic()
    await asyncio.gather(*(one(index) for index in range(calls)))
    result.wall_seconds = time.monotonic() - started
    return result


def _print_result(result: ProfileResult) -> None:
    latencies = sorted(result.latencies_ms)
    print(
        f"{result.name}: calls={result.calls} success={result.succeeded} failed={result.failed} "
        f"concurrency={result.concurrency} modules={result.modules}"
    )
    print(f"  wall={result.wall_seconds:.3f}s throughput={result.throughput_rps:.1f} calls/s")
    if latencies:
        print(
            "  latency_ms "
            f"min={latencies[0]:.2f} p50={_percentile(latencies, 50):.2f} "
            f"p90={_percentile(latencies, 90):.2f} p99={_percentile(latencies, 99):.2f} "
            f"max={latencies[-1]:.2f} mean={statistics.fmean(latencies):.2f}"
        )
    if result.errors:
        print(f"  sample_errors={result.errors}")


async def main(profile: str) -> None:
    if not deno_module.deno_runtime_available():
        raise RuntimeError("Deno runtime is not available on PATH")

    configurations = {
        "small": (1, _int_env("CUSTOMER_TOOLKIT_PERF_SMALL_CALLS", 100), 1),
        "burst": (
            1,
            _int_env("CUSTOMER_TOOLKIT_PERF_BURST_CALLS", 500),
            _int_env("CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY", 50),
        ),
        "scale": (
            _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_MODULES", 10),
            _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CALLS", 1000),
            _int_env("CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY", 50),
        ),
    }
    selected = configurations if profile == "all" else {profile: configurations[profile]}
    pool = SandboxWorkerPool()
    pool._stop_eviction.set()
    pool._eviction_thread.join(timeout=2.0)
    try:
        with patch.object(deno_module, "get_sandbox_worker_pool", return_value=pool):
            results = [
                await _run_profile(name=name, modules=modules, calls=calls, concurrency=concurrency)
                for name, (modules, calls, concurrency) in selected.items()
            ]
    finally:
        pool.shutdown()
        await shutdown_sandbox_worker_pool()

    for result in results:
        _print_result(result)
    total_calls = sum(result.calls for result in results)
    total_succeeded = sum(result.succeeded for result in results)
    assert total_succeeded >= total_calls * 0.99, f"Expected >=99% success, got {total_succeeded}/{total_calls}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", choices=("small", "burst", "scale", "all"), default="all")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.profile))
