#!/usr/bin/env python3
"""Measure reporting invalidation on a disposable, fully migrated local ledger.

Appends synthetic events; never clears ledger data. Temporarily disables ONLY the
reporting invalidation trigger for the control and restores it in finally. Other
ledger triggers/indexes remain active. Requires an idle es287_performance database;
do not run alongside reporting workers or other benchmarks. No provider calls.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import statistics
import sys
import time

import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--events-per-writer", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    url = sa.engine.make_url(args.database_url)
    if url.host not in {"127.0.0.1", "localhost"} or url.database != "es287_performance":
        parser.error("Only disposable local es287_performance is allowed")
    if not 1 <= args.events_per_writer <= 5000 or not 1 <= args.rounds <= 5:
        parser.error("events-per-writer=1..5000 and rounds=1..5 required")
    engine = sa.create_engine(url, pool_size=8, max_overflow=0)
    now = datetime.now(timezone.utc)
    params = canonical_usage_params(tenant_name="es287_performance", created_at=now, total_cost_usd=Decimal("0.001"))
    params.update(now=now, metadata=json.dumps({"operation": "chat", "fixture": "write-probe", "wide": "x" * 2048}))
    statement = sa.text(
        """INSERT INTO llm_usage_events (
            created_at, tenant_name, user_id, principal_type, provider, model_name,
            input_tokens, output_tokens, total_cost_usd, input_cost_usd,
            pricing_version, success, metadata,
        """
        + CANONICAL_USAGE_COLUMNS_SQL
        + """ ) VALUES (:now, 'es287_performance', 'write-probe', 'human', 'benchmark',
            'write-probe', 1000, 100, 0.001, 0.001, 'benchmark', true, CAST(:metadata AS jsonb),
        """
        + CANONICAL_USAGE_VALUES_SQL
        + ")"
    )
    with engine.connect() as connection:
        triggers = connection.execute(
            sa.text("""SELECT tgname, tgenabled FROM pg_trigger
            WHERE tgrelid = 'llm_usage_events'::regclass AND NOT tgisinternal ORDER BY tgname""")
        ).all()
        if dict(triggers).get("llm_usage_summary_invalidate") != "O":
            raise RuntimeError("Expected normally enabled reporting trigger before starting")
        print(
            json.dumps(
                {"postgres": connection.scalar(sa.text("SHOW server_version")), "triggers": [list(r) for r in triggers]}
            ),
            flush=True,
        )

    def writer() -> list[float]:
        timings = []
        with engine.connect() as connection:
            for _ in range(args.events_per_writer):
                start = time.perf_counter()
                with connection.begin():
                    connection.execute(statement, params)
                timings.append((time.perf_counter() - start) * 1000)
        return timings

    def toggle(enabled: bool) -> None:
        with engine.begin() as connection:
            connection.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            connection.execute(
                sa.text(
                    f"ALTER TABLE llm_usage_events {'ENABLE' if enabled else 'DISABLE'} "
                    "TRIGGER llm_usage_summary_invalidate"
                )
            )

    results = []
    try:
        for concurrency in (1, 4, 8):
            for trial in range(args.rounds):
                for enabled in (False, True) if trial % 2 == 0 else (True, False):
                    toggle(enabled)
                    with engine.connect() as connection:
                        before = connection.scalar(sa.text("SELECT COUNT(*) FROM usage_summary_dirty"))
                    start = time.perf_counter()
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        timings = sorted(t for group in pool.map(lambda _: writer(), range(concurrency)) for t in group)
                    elapsed = time.perf_counter() - start
                    with engine.connect() as connection:
                        delta = connection.scalar(sa.text("SELECT COUNT(*) FROM usage_summary_dirty")) - before
                    assert delta == (len(timings) if enabled else 0), (enabled, delta, len(timings))
                    row = {
                        "writers": concurrency,
                        "trial": trial,
                        "reporting_trigger": enabled,
                        "events": len(timings),
                        "markers": delta,
                        "events_per_second": round(len(timings) / elapsed, 1),
                        "p50_ms": round(statistics.median(timings), 3),
                        "p95_ms": round(timings[int(len(timings) * 0.95) - 1], 3),
                        "p99_ms": round(timings[int(len(timings) * 0.99) - 1], 3),
                    }
                    results.append(row)
                    print(json.dumps(row), flush=True)
    finally:
        toggle(True)
        engine.dispose()
    print(json.dumps({"results": results}), flush=True)


if __name__ == "__main__":
    main()
