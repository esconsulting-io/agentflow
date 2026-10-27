#!/usr/bin/env python3
"""Measure actual bundled prompt reads on a migrated disposable local PostgreSQL DB.

Requires CHAT_BENCH_DATABASE_URL naming chat_latency_benchmark on localhost.
Uses the integration regression's owned fixtures and real builders/SQL/caches.
--source-root selects a separate baseline checkout; the current test harness is
used for both revisions. No model/provider calls or simulated latency. Results
are preparation timings, not a prediction of deployed time to first token.
"""

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import statistics
import sys
import time
from uuid import UUID

import pytest
from sqlalchemy import make_url


async def benchmark(args):
    url = make_url(os.environ["CHAT_BENCH_DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1"} or url.database != "chat_latency_benchmark":
        raise ValueError("Only disposable local chat_latency_benchmark is allowed")
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
    os.environ["TENANT"] = "chat_latency_benchmark"
    sys.path.insert(0, str(args.source_root.resolve()))
    import framework.database.connection  # noqa: F401 - initialize database contracts before context

    helper_path = Path(__file__).resolve().parents[1] / "tests/integration/test_prompt_preparation_checkouts.py"
    spec = importlib.util.spec_from_file_location("prompt_benchmark_fixture", helper_path)
    helper = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = helper
    spec.loader.exec_module(helper)
    rows = []
    sequence = itertools.count(1)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(helper, "uuid4", lambda: UUID(int=next(sequence)))
        for count in args.rows:
            for chats in args.chats:
                async with helper.preparation_fixture(monkeypatch, count) as (db, registry, _ids):
                    expected = None
                    samples = {
                        name: [] for name in ("cold_pool_cold_cache", "warm_pool_cold_cache", "warm_pool_warm_cache")
                    }
                    for _ in range(args.iterations):
                        for phase in samples:
                            if phase != "warm_pool_warm_cache":
                                registry._cache.clear()
                            if phase == "cold_pool_cold_cache":
                                await db.engine.dispose()
                            async with helper.counted_pool(db) as counters:
                                start = time.perf_counter()
                                results = await asyncio.gather(
                                    *(
                                        registry.build_blocks("MainAgent", names=helper.NAMES, raise_on_error=True)
                                        for _ in range(chats)
                                    )
                                )
                                elapsed_ms = (time.perf_counter() - start) * 1000
                            assert all(result == results[0] for result in results)
                            digest = hashlib.sha256(json.dumps(results[0], sort_keys=True).encode()).hexdigest()
                            if expected is None:
                                expected = digest
                            assert digest == expected, "Rendered context changed between cold/warm phases"
                            samples[phase].append(asdict(counters) | {"elapsed_ms": elapsed_ms})
                    for phase, measurements in samples.items():
                        durations = sorted(row["elapsed_ms"] for row in measurements)
                        rows.append(
                            {
                                "catalog_rows": count,
                                "chats": chats,
                                "phase": phase,
                                "iterations": len(durations),
                                "median_ms": statistics.median(durations),
                                "p95_ms": durations[max(0, int(len(durations) * 0.95) - 1)],
                                "rendered_sha256": expected,
                                "counts": {
                                    key: sorted({row[key] for row in measurements})
                                    for key in ("checkouts", "connects", "peak", "statements", "active")
                                },
                                "samples": measurements,
                            }
                        )
    print(json.dumps({"source_root": str(args.source_root), "results": rows}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--rows", type=int, nargs="+", default=[1, 50])
    parser.add_argument("--chats", type=int, nargs="+", default=[1, 3])
    args = parser.parse_args()
    if args.iterations < 1 or min(args.rows) < 1 or min(args.chats) < 1:
        parser.error("iterations, rows and chats must be positive")
    asyncio.run(benchmark(args))
