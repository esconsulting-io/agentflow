#!/usr/bin/env python3
"""Reproducible synthetic reporting benchmark; disposable local database ONLY.

Requires a fully migrated database named es287_performance on localhost.
Clears its synthetic usage and reuses synthetic conversations. Never use a cloned/live tenant.
Runs the previous eight reads and new single SQL read, verifies exact totals equivalence,
and measures repeated reads with concurrent clients. No model/provider calls.
"""

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time

import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.endpoints.usage import _usage_summary_query
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)

QUERY_NAMES = (
    "totals_sql",
    "by_day_sql",
    "by_day_model_sql",
    "by_model_sql",
    "by_user_sql",
    "by_agent_sql",
    "monthly_spend_sql",
    "monthly_user_spend_sql",
)


def queries(source: str) -> list[sa.TextClause]:
    # Preserve the baseline helper, including its original conversation join.
    namespace = {"sa": sa}
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "_USAGE_ROWS_CTE" for target in node.targets
        ):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "benchmark-cte", "exec"), namespace)
        if isinstance(node, ast.FunctionDef) and node.name == "_usage_query":
            exec(compile(ast.Module(body=[node], type_ignores=[]), "benchmark-query-helper", "exec"), namespace)
    helper = next(
        n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_usage_rows_by_agent_select"
    )
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "benchmark-agent-query", "exec"), namespace)
    function = next(
        n for n in ast.parse(source).body if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_usage_summary"
    )
    assignments = {
        node.targets[0].id: node.value
        for node in function.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in QUERY_NAMES
    }
    statements = [
        eval(
            compile(ast.Expression(assignments[name]), "benchmark-query", "eval"),
            namespace,
        )
        for name in QUERY_NAMES
    ]
    if isinstance(statements[0], str):
        return [
            _usage_summary_query(
                {name.removesuffix("_sql"): query for name, query in zip(QUERY_NAMES, statements, strict=True)}
            )
        ]
    return statements


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--rows", type=int, default=750000)
    parser.add_argument("--baseline-ref", default="149d31d0d")
    parser.add_argument("--seed", action="store_true")
    parser.add_argument(
        "--live-hour-events",
        type=int,
        default=0,
        help="Append a synthetic current-hour burst, without rebuilding historical buckets",
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--runs", type=int, default=12)
    parser.add_argument("--plans", action="store_true", help="Print EXPLAIN ANALYZE/BUFFERS for each variant")
    args = parser.parse_args()
    if not 0 <= args.live_hour_events <= 250000 or (args.seed and args.live_hour_events):
        parser.error("live-hour-events=0..250000; cannot combine with --seed")
    url = sa.engine.make_url(args.database_url)
    if url.host not in {"127.0.0.1", "localhost"} or url.database != "es287_performance":
        parser.error("Only the disposable local es287_performance database is allowed")
    if not 1 <= args.rows <= 20000000 or not 1 <= args.concurrency <= 16 or not 1 <= args.runs <= 100:
        parser.error("rows=1..20M, concurrency=1..16, runs=1..100 required")
    engine = sa.create_engine(url, pool_size=args.concurrency, max_overflow=0)
    now = datetime.now(timezone.utc)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29)
    params = {
        "tenant": "es287_performance",
        "since": since,
        "month_since": month,
        "earliest": min(since, month),
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "hour": now.replace(minute=0, second=0, microsecond=0),
        "until": now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
    }
    monthly = {**params, "since": month}
    if args.seed or args.live_hour_events:
        event_count = args.live_hour_events or args.rows
        with engine.begin() as connection:
            if args.seed:
                connection.execute(sa.text("TRUNCATE llm_usage_events, tenant_month_spend CASCADE"))
            connection.execute(
                sa.text("""
                INSERT INTO agents (id, name, is_system_agent, is_active)
                SELECT 'benchmark-agent-' || g, 'Benchmark Agent ' || g, FALSE, TRUE
                FROM generate_series(0, 99) g ON CONFLICT (id) DO NOTHING
            """)
            )
            connection.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, agent_id, is_active, origin_type)
                SELECT 'benchmark-conversation-' || g, 'benchmark-user', 'Synthetic benchmark',
                       'benchmark-agent-' || (g % 100), TRUE, 'user_chat'
                FROM generate_series(0, :conversations) g ON CONFLICT (id) DO NOTHING
            """),
                {"conversations": event_count // 10},
            )
            # Seed synthetic history without executing unrelated accounting triggers.
            # This switch is confined to this transaction in the guarded fixture DB.
            if args.seed:
                connection.execute(sa.text("ALTER TABLE llm_usage_events DISABLE TRIGGER USER"))
            charge = canonical_usage_params(
                tenant_name="es287_performance", created_at=now, total_cost_usd=Decimal("0.00123456789")
            )
            seed_params = {**charge, "since": since, "now": now, "live": bool(args.live_hour_events)}
            for start in range(1, event_count + 1, 100000):
                connection.execute(
                    sa.text(
                        """
                    INSERT INTO llm_usage_events (
                        created_at, tenant_name, user_id, principal_type, agent_id, agent_name,
                        conversation_id, provider, model_name, input_tokens, output_tokens,
                        total_cost_usd, input_cost_usd, pricing_version, success, metadata,
                """
                        + CANONICAL_USAGE_COLUMNS_SQL
                        + """
                    ) SELECT CASE WHEN :live THEN CAST(:now AS timestamptz)
                             ELSE :since + (g % 30) * INTERVAL '1 day' END, 'es287_performance',
                        'benchmark-user-' || (g % 1000), 'human',
                        CASE WHEN g % 4 <> 0 THEN 'benchmark-agent-' || (g % 100) END, NULL,
                        'benchmark-conversation-' || (g / 10), 'benchmark', 'model-' || (g % 20),
                        1000, 100, 0.00123456789, 0.00123456789, 'benchmark', g % 20 <> 0,
                        jsonb_build_object('operation', CASE WHEN g % 10 = 0 THEN 'embedding' ELSE 'chat' END,
                                           'fixture_metadata', repeat(md5(g::text), 64)),
                """
                        + CANONICAL_USAGE_VALUES_SQL
                        + """
                    FROM generate_series(CAST(:start AS bigint), CAST(:end AS bigint)) g
                """
                    ),
                    {**seed_params, "start": start, "end": min(start + 99999, event_count)},
                )
                print(f"seeded={min(start + 99999, event_count)}", flush=True)
            if args.seed:
                connection.execute(sa.text("ALTER TABLE llm_usage_events ENABLE TRIGGER USER"))
        if args.live_hour_events:
            print("Current-hour burst committed with normal accounting/capture triggers; rerun benchmark.", flush=True)
            return
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(sa.text("VACUUM (ANALYZE, PARALLEL 0) llm_usage_events"))
            connection.execute(sa.text("VACUUM (ANALYZE, PARALLEL 0) conversations"))
        print("Synthetic fixture ready; run backfill_usage_summary.py, then rerun WITHOUT --seed.", flush=True)
        return
    with engine.connect() as connection:
        print(
            dict(
                connection.execute(
                    sa.text("""
            SELECT count(*) AS ledger_rows,
                   pg_size_pretty(pg_total_relation_size('llm_usage_events')) AS ledger_size
            FROM llm_usage_events
        """)
                )
                .mappings()
                .one()
            ),
            flush=True,
        )
    baseline = queries(
        subprocess.check_output(["git", "show", f"{args.baseline_ref}:app/endpoints/usage.py"], text=True)
    )
    candidate = queries(Path("app/endpoints/usage.py").read_text())

    def run(statements):
        start = time.perf_counter()
        output = []
        with engine.connect() as connection:
            for index, statement in enumerate(statements):
                rows = connection.execute(statement, monthly if index >= 6 else params).mappings().all()
                if len(statements) == 1:
                    sections = rows[0]
                    assert sections["ready"], "Run the explicit closed-day backfill before benchmarking"
                    output = [
                        sorted(
                            json.loads(sections[name.removesuffix("_sql")], parse_float=Decimal),
                            key=lambda row: json.dumps(row, default=str, sort_keys=True),
                        )
                        for name in QUERY_NAMES
                    ]
                else:
                    output.append(
                        sorted(
                            (dict(row) for row in rows), key=lambda row: json.dumps(row, default=str, sort_keys=True)
                        )
                    )
        return time.perf_counter() - start, output

    baseline_first, expected = run(baseline)
    candidate_first, actual = run(candidate)
    for name, before, after in zip(QUERY_NAMES, expected, actual, strict=True):
        if name == "by_agent_sql":
            # Intentional contract change: legacy rows without recorded agent
            # attribution stay unattributed instead of joining conversations.
            for metric in ("cost_usd", "requests"):
                assert sum(row[metric] for row in before) == sum(row[metric] for row in after), metric
        else:
            assert before == after, f"Summary output differs from the baseline: {name}"
    print(
        f"exact_totals_equivalence=PASS (legacy agent regrouping intentional) "
        f"baseline_first={baseline_first:.3f}s candidate_first={candidate_first:.3f}s",
        flush=True,
    )
    for name, statements in (("baseline", baseline), ("candidate", candidate)):
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            elapsed = sorted(executor.map(lambda _, statements=statements: run(statements)[0], range(args.runs)))
        print(
            json.dumps(
                {
                    "variant": name,
                    "concurrency": args.concurrency,
                    "runs": args.runs,
                    "p50_s": statistics.median(elapsed),
                    "p95_s": elapsed[math.ceil(len(elapsed) * 0.95) - 1],
                    "max_s": max(elapsed),
                }
            ),
            flush=True,
        )
        if args.plans:
            with engine.connect() as connection:
                for index, statement in enumerate(statements):
                    plan = connection.scalar(
                        sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement.text),
                        monthly if index >= 6 else params,
                    )
                    print(json.dumps({"variant": name, "query": QUERY_NAMES[index], "plan": plan}), flush=True)
    engine.dispose()


if __name__ == "__main__":
    main()
