#!/usr/bin/env python3
"""Measure physical connections separately from pooled sessions on local PostgreSQL.

Read-only SELECT 1 workload; CHAT_BENCH_DATABASE_URL must name the disposable
local chat_latency_benchmark database. Simultaneous borrowers are held at a
barrier to make overflow/reuse counts reproducible, not to model chat latency.
The larger retained pool is a diagnostic comparison, not a production default.
"""

import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from sqlalchemy import event, make_url, text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


async def measure(*, pool_size: int, concurrency: int, waves: int = 3) -> dict:
    url = make_url(os.environ["CHAT_BENCH_DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1"} or url.database != "chat_latency_benchmark":
        raise ValueError("Only disposable local chat_latency_benchmark is allowed")
    database = PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string=url.render_as_string(hide_password=False),
            pool_size=pool_size,
            max_overflow=15 - pool_size,
            pool_pre_ping=True,
        )
    )
    await database.initialize()
    engine = database.engine
    assert engine is not None
    connects: list[float] = []
    closes = 0
    checkouts = 0

    @event.listens_for(engine.sync_engine, "do_connect")
    def connecting(_dialect, record, _args, _kwargs):
        record.info["benchmark_connect_start"] = time.perf_counter()

    @event.listens_for(engine.sync_engine, "connect")
    def connected(_connection, record):
        connects.append((time.perf_counter() - record.info["benchmark_connect_start"]) * 1000)

    @event.listens_for(engine.sync_engine, "close")
    def closed(_connection, _record):
        nonlocal closes
        closes += 1

    @event.listens_for(engine.sync_engine, "checkout")
    def checked_out(_connection, _record, _proxy):
        nonlocal checkouts
        checkouts += 1

    measurements = []
    try:
        for wave in range(waves):
            barrier = asyncio.Barrier(concurrency)
            previous_connects, previous_closes, previous_checkouts = len(connects), closes, checkouts

            async def borrow(wave_barrier: asyncio.Barrier):
                async with database.async_session_factory() as session:
                    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
                    await wave_barrier.wait()

            started = time.perf_counter()
            await asyncio.wait_for(asyncio.gather(*(borrow(barrier) for _ in range(concurrency))), timeout=30)
            measurements.append(
                {
                    "wave": wave + 1,
                    "physical_connections_created": len(connects) - previous_connects,
                    "physical_connections_closed": closes - previous_closes,
                    "pool_checkouts": checkouts - previous_checkouts,
                    "elapsed_ms": (time.perf_counter() - started) * 1000,
                }
            )
        expected_connects = concurrency + (waves - 1) * max(0, concurrency - pool_size)
        assert len(connects) == expected_connects, (connects, expected_connects)
        assert checkouts == concurrency * waves
        return {
            "pool_size": pool_size,
            "max_overflow": 15 - pool_size,
            "concurrency": concurrency,
            "waves": measurements,
            "physical_connections_created_total": len(connects),
            "pool_checkouts_total": checkouts,
            "successful_connection_open_ms": connects,
            "held_connections_before_shutdown": len(connects) - closes,
        }
    finally:
        await database.close()


async def main():
    results = []
    for pool_size, concurrency in [(5, 1), (5, 5), (5, 12), (12, 12)]:
        observed = Counter()
        durations = []

        def increment(name, *, include_tenant, counts=observed):
            assert include_tenant is False
            counts[name] += 1

        def histogram(name, value, *, include_tenant, samples=durations):
            assert name == "database.connection.open_seconds" and include_tenant is False
            samples.append(value)

        with (
            patch("framework.database.connection_metrics.safe_increment", increment),
            patch("framework.database.connection_metrics.safe_histogram", histogram),
        ):
            result = await measure(pool_size=pool_size, concurrency=concurrency)
        expected = result["physical_connections_created_total"]
        assert observed == {
            "database.connection.attempt": expected,
            "database.connection.opened": expected,
            "database.connection.closed": expected,
        }
        assert len(durations) == expected
        result["application_metrics_including_shutdown"] = dict(observed)
        result["application_open_seconds"] = durations
        results.append(result)
    print(
        json.dumps(
            {
                "kind": "local_connection_lifecycle_experiment_not_live_trace_attribution",
                "caveat": "Burst barriers deliberately hold all borrowers; timings are not chat latency.",
                "results": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
