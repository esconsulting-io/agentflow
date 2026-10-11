#!/usr/bin/env python3
"""Read-only pool retention A/B; never changes deployment or DB settings."""

import argparse
import asyncio
import json
import os
import statistics
import time

from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool


def _summary(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "median_ms": round(statistics.median(ordered) * 1000, 3),
        "p95_ms": round(ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)] * 1000, 3),
        "max_ms": round(ordered[-1] * 1000, 3),
    }


async def _profile(url: str, retained: int, capacity: int, concurrency: int, waves: int) -> dict:
    engine = create_async_engine(
        url, pool_size=retained, max_overflow=capacity - retained, pool_pre_ping=True, pool_timeout=10
    )
    totals = {"attempts": 0, "opens": 0, "closes": 0, "checkouts": 0, "checkins": 0, "invalidations": 0}
    connect_times, acquire_times, query_times = [], [], []

    def attempt(_dialect, record, _args, _kwargs):
        totals["attempts"] += 1
        record.info["benchmark_connect_started"] = time.perf_counter()

    def opened(_connection, record):
        totals["opens"] += 1
        connect_times.append(time.perf_counter() - record.info.pop("benchmark_connect_started"))

    def counter(name):
        def count(*_args):
            totals[name] += 1

        return count

    event.listen(engine.sync_engine, "do_connect", attempt)
    event.listen(engine.sync_engine, "connect", opened)
    for event_name, metric in (
        ("close", "closes"),
        ("checkout", "checkouts"),
        ("checkin", "checkins"),
        ("invalidate", "invalidations"),
    ):
        event.listen(engine.sync_engine, event_name, counter(metric))
    rounds = []
    try:
        for wave in range(waves):
            barrier = asyncio.Barrier(concurrency)
            started = time.perf_counter()
            before = dict(totals)
            pids = []

            async def query(wave_barrier, wave_pids):
                acquire_started = time.perf_counter()
                async with engine.connect() as connection:
                    acquire_times.append(time.perf_counter() - acquire_started)
                    # Hold each checkout until the wave reaches its declared
                    # concurrency. This prevents fast SELECTs hiding overflow.
                    await asyncio.wait_for(wave_barrier.wait(), timeout=15)
                    query_started = time.perf_counter()
                    wave_pids.append(await connection.scalar(text("SELECT pg_backend_pid()")))
                    query_times.append(time.perf_counter() - query_started)

            tasks = [asyncio.create_task(query(barrier, pids)) for _ in range(concurrency)]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            rounds.append(
                {
                    "wave": wave + 1,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                    "physical_opens": totals["opens"] - before["opens"],
                    "checkouts": totals["checkouts"] - before["checkouts"],
                    "backend_pids": sorted(set(pids)),
                }
            )
        if engine.sync_engine.pool.checkedout() != 0:
            raise RuntimeError("Benchmark leaked a checked-out connection")
    finally:
        await engine.dispose()
    return {
        "retained": retained,
        "capacity": capacity,
        "waves": rounds,
        "totals_after_dispose": totals,
        "physical_open": _summary(connect_times),
        "acquire_including_connect_and_pre_ping": _summary(acquire_times),
        "select_client_wall_time": _summary(query_times),
    }


async def _run(args) -> dict:
    raw_url = os.environ.get(args.database_url_env)
    if not raw_url:
        raise ValueError(f"{args.database_url_env} is required")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        raise ValueError("The benchmark requires a PostgreSQL database")
    url = url.set(drivername="postgresql+asyncpg")
    if url.host not in {"localhost", "127.0.0.1", "::1"} and not args.allow_remote:
        raise ValueError("Remote benchmarks require an explicitly approved scope and --allow-remote")
    # Inspect supply with a separate single connection; keep it out of A/B counts.
    probe = create_async_engine(url, poolclass=NullPool)
    try:
        async with probe.connect() as connection:
            maximum = int(await connection.scalar(text("SHOW max_connections")))
    finally:
        await probe.dispose()
    output = {
        "database_max_connections": maximum,
        "concurrency": args.concurrency,
        "provider_inference": "excluded",
        "baseline": await _profile(url, args.baseline, args.capacity, args.concurrency, args.waves),
        "candidate": await _profile(url, args.candidate, args.capacity, args.concurrency, args.waves),
        "fleet_budget": {"status": "unverified: supply allocation and fleet inputs required"},
    }
    inputs = (args.replicas, args.workers, args.tenant_pools, args.vector_max, args.reserved, args.other_connections)
    if all(value is not None for value in inputs):
        processes = args.replicas * args.workers
        readiness = processes  # connection.py reserves a separate one-slot readiness pool per process.
        peak = processes * args.tenant_pools * (args.capacity + args.vector_max) + readiness
        available = maximum - args.reserved - args.other_connections
        output["fleet_budget"] = {
            "peak_application_connections": peak,
            "readiness_connections": readiness,
            "available_after_reserved_and_other_clients": available,
            "headroom": available - peak,
            "status": "within declared budget" if peak <= available else "exceeds declared budget",
        }
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    parser.add_argument("--allow-remote", action="store_true")
    parser.add_argument("--baseline", type=int, default=5)
    parser.add_argument("--candidate", type=int, default=12)
    parser.add_argument("--capacity", type=int, default=15)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--waves", type=int, default=3)
    for name in ("replicas", "workers", "tenant-pools", "vector-max", "reserved", "other-connections"):
        parser.add_argument(f"--{name}", type=int)
    args = parser.parse_args()
    if not (1 <= args.baseline <= args.capacity and 1 <= args.candidate <= args.capacity):
        parser.error("retained sizes must be positive and no larger than fixed capacity")
    if not 1 <= args.concurrency <= args.capacity or args.waves < 2:
        parser.error("concurrency must fit capacity and at least two waves are required")
    fleet = (args.replicas, args.workers, args.tenant_pools, args.vector_max, args.reserved, args.other_connections)
    if any(value is not None for value in fleet) and (
        not all(value is not None and value >= 0 for value in fleet) or any(value == 0 for value in fleet[:3])
    ):
        parser.error("provide every fleet input; replica, worker and tenant-pool counts must be positive")
    print(json.dumps(asyncio.run(_run(args)), indent=2))


if __name__ == "__main__":
    main()
