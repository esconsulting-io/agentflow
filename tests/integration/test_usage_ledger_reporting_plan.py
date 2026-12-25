"""Lifetime reports must read compact ledger indexes rather than wide metadata rows."""

from datetime import datetime, timezone
from decimal import Decimal
import importlib
from unittest.mock import AsyncMock

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

import agentflow_core.app.endpoints.usage as usage_endpoint
from agentflow_core.billing.usage_rows import usage_rows_cte
from agentflow_core.budget.contributions import BudgetReportingEntitlement, get_budget_reporting_entitlement_provider
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_ledger_reporting_keeps_exact_totals_and_index_only_reads_at_scale(requires_database, monkeypatch):
    migration = importlib.import_module("agentflow_core.migrations.versions.0450_usage_ledger_reporting_indexes")
    maintenance = importlib.import_module("agentflow_core.migrations.versions.0451_usage_ledger_visibility")
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    queries = {}

    class Captured(Exception):
        pass

    scope_queries = usage_endpoint.scope_usage_metrics_queries

    def capture(specs, entitlement, context):
        assert entitlement == BudgetReportingEntitlement.all_history()
        queries.update(
            {name: statement for name, statement, _params, _mode in scope_queries(specs, entitlement, context)}
        )
        raise Captured

    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", AsyncMock())
    # With no extension reporting-entitlement provider registered, reports see all history.
    assert get_budget_reporting_entitlement_provider() is None
    monkeypatch.setattr(usage_endpoint, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(usage_endpoint, "scope_usage_metrics_queries", capture)
    with pytest.raises(Captured):
        await usage_endpoint.get_usage_metrics(
            current_user=authenticated_principal_fixture(user_id="report-user", tenant_name="reporting"),
            range_="all",
            top_limit=100,
            include_comparison=False,
        )
    try:
        async with db.engine.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            try:
                await connection.execute(
                    sa.text("""
                    CREATE TEMP TABLE llm_usage_events (
                        id text PRIMARY KEY, tenant_name text, created_at timestamptz,
                        user_id text, principal_type text, budget_subject_key text,
                        attribution_subject_key text, attribution_provider text,
                        attribution_subject_type text, attribution_subject_id text,
                        budget_reporting_lineage jsonb, agent_id text, agent_name text,
                        conversation_id text, provider text, model_name text,
                        input_tokens bigint, output_tokens bigint, cached_tokens bigint,
                        cache_write_tokens bigint, reasoning_tokens bigint,
                        accounting_contract_version smallint, total_cost_usd numeric,
                        duration_ms float8, success boolean, metadata jsonb,
                        price_snapshot jsonb
                    )
                """)
                )
                await connection.execute(
                    sa.text("CREATE TEMP TABLE llm_usage_adjustments (usage_event_id text, amount_usd numeric)")
                )
                await connection.execute(
                    sa.text("CREATE TEMP TABLE conversations (owner_user_id text, created_at timestamp)")
                )
                await connection.execute(
                    sa.text("CREATE TEMP TABLE usage_summary_state (LIKE public.usage_summary_state)")
                )
                await connection.execute(
                    sa.text("CREATE TEMP TABLE usage_summary_daily AS TABLE public.usage_summary_daily WITH NO DATA")
                )
                for _name, statement in migration._INDEXES:
                    # PostgreSQL does not build temporary-table indexes concurrently.
                    await connection.execute(sa.text(statement.replace("CONCURRENTLY ", "")))
                for size in (1, 10000):
                    await connection.execute(sa.text("TRUNCATE llm_usage_events, llm_usage_adjustments"))
                    await connection.execute(
                        sa.text("""
                        INSERT INTO llm_usage_events
                            (id, tenant_name, created_at, user_id, principal_type, provider,
                             model_name, input_tokens, output_tokens, accounting_contract_version,
                             total_cost_usd, duration_ms, success, metadata, price_snapshot)
                        SELECT n::text, 'reporting', timestamp '2000-12-01', 'user', 'human',
                               'provider', 'model' || (n % 6)::text, 2, 1, 1, 0.01, 10, true,
                               CASE WHEN n % 10 = 1 THEN NULL ELSE jsonb_build_object(
                                   'operation', CASE WHEN n % 10 = 0 THEN 'embedding' ELSE 'chat' END,
                                   'payload', repeat(md5(n::text), 1024)) END,
                               jsonb_build_object('evidence', (
                                   SELECT string_agg(md5(n::text || ':' || k::text), '')
                                   FROM generate_series(1, 32) k
                               ))
                        FROM generate_series(1, :size) n
                    """),
                        {"size": size},
                    )
                    await connection.execute(sa.text("INSERT INTO llm_usage_adjustments VALUES ('1', 0.5)"))

                    def migrate(sync_connection):
                        context = MigrationContext.configure(sync_connection)
                        with context.begin_transaction(), Operations.context(context):
                            maintenance.upgrade()

                    # Start with newly inserted, unvacuumed rows, as on dev-next.
                    # The rollout must establish visibility, not assume it exists.
                    await connection.commit()
                    await connection.run_sync(migrate)
                    await connection.execute(sa.text("ANALYZE llm_usage_adjustments"))
                    query = sa.text(
                        usage_rows_cte()
                        + """
                        SELECT count(*) AS requests, sum(input_tokens) AS input_tokens,
                               sum(total_cost_usd) AS cost,
                               count(*) FILTER (WHERE is_embedding) AS embeddings
                        FROM usage_rows
                    """
                    )
                    params = {"tenant": "reporting", "since": datetime(1970, 1, 1, tzinfo=timezone.utc)}
                    row = (await connection.execute(query, params)).mappings().one()
                    assert dict(row) == {
                        "requests": size,
                        "input_tokens": size * 2,
                        "cost": Decimal(size) / 100 + Decimal("0.5"),
                        "embeddings": size // 10,
                    }
                    if size == 10000:
                        plan = (
                            await connection.execute(
                                sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(query)),
                                params,
                            )
                        ).scalar_one()

                        def ledger_scans(node):
                            if node.get("Relation Name") == "llm_usage_events":
                                yield node
                            for child in node.get("Plans", []):
                                yield from ledger_scans(child)

                        scans = list(ledger_scans(plan[0]["Plan"]))
                        assert scans, plan
                        # One point lookup may validate the linked adjustment.
                        # Reading the report or classifying embeddings must not
                        # fetch wide heap rows as the event count grows.
                        heap_rows = sum(
                            scan["Heap Fetches"]
                            if scan["Node Type"] == "Index Only Scan"
                            else (
                                scan["Actual Rows"]
                                + scan.get("Rows Removed by Filter", 0)
                                + scan.get("Rows Removed by Index Recheck", 0)
                            )
                            * scan["Actual Loops"]
                            for scan in scans
                        )
                        assert heap_rows <= 1, plan

                        # Exercise the endpoint's actual statements, not a test
                        # rewrite that could hide a repeated full-ledger scan.
                        reporting_params = {
                            **params,
                            "history_since": datetime(1970, 1, 1),
                            "top_limit": 100,
                        }
                        model_plan = (
                            await connection.execute(
                                sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(queries["request_metrics"])),
                                reporting_params,
                            )
                        ).scalar_one()[0]["Plan"]
                        visited = sum(scan["Actual Rows"] * scan["Actual Loops"] for scan in ledger_scans(model_plan))
                        # Totals and daily model counts each scan once; embedding
                        # classification and one adjustment lookup are additional.
                        assert visited <= size * 2 + size // 10 + 1, model_plan

                        # Publish this model/day in session-local summary tables.
                        # A warm trend must avoid a second 10k-row ledger pass.
                        await connection.execute(
                            sa.text(
                                "INSERT INTO usage_summary_state (tenant_name, covered_before) "
                                "VALUES ('reporting', '2000-12-02')"
                            )
                        )
                        await connection.execute(
                            sa.text("""
                            INSERT INTO usage_summary_daily (tenant_name, usage_day, dimension, provider, model_name,
                                requests, projection_version)
                            SELECT tenant_name, date '2000-12-01', 'model', provider, model_name, COUNT(*), 3
                            FROM llm_usage_events GROUP BY tenant_name, provider, model_name
                        """)
                        )
                        await connection.execute(
                            sa.text("""
                            INSERT INTO usage_summary_daily (tenant_name, usage_day, dimension, user_id,
                                principal_type, requests, projection_version)
                            VALUES ('reporting','2000-12-01','total',NULL,NULL,10000,3),
                                   ('reporting','2000-12-01','user','user','human',10000,3),
                                   ('reporting','2000-12-01','agent',NULL,NULL,9000,3)
                        """)
                        )
                        warm_plan = (
                            await connection.execute(
                                sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(queries["request_metrics"])),
                                reporting_params,
                            )
                        ).scalar_one()[0]["Plan"]
                        warm_visits = sum(
                            scan["Actual Rows"] * scan["Actual Loops"] for scan in ledger_scans(warm_plan)
                        )
                        assert warm_visits <= size + size // 10 + 1, warm_plan

                        await connection.execute(sa.text("SET work_mem = '64kB'"))
                        for name in ("conversation_activity", "active_users_by_day", "usage_by_user", "usage_heatmap"):
                            user_plan = (
                                await connection.execute(
                                    sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(queries[name])),
                                    reporting_params,
                                )
                            ).scalar_one()[0]["Plan"]
                            # Repeated events for one user must not spill a large
                            # distinct-user sort, even with the minimum work_mem.
                            assert user_plan["Temp Written Blocks"] == 0, (name, user_plan)

                        # Upgraded days must serve all three breakdowns without touching historical events.
                        await connection.execute(
                            sa.text("""
                            UPDATE usage_summary_daily SET duration_samples=requests, duration_sum_ms=requests*10
                            WHERE dimension <> 'model'
                        """)
                        )
                        for name in ("usage_by_day", "usage_by_user", "usage_by_agent"):
                            result = (await connection.execute(queries[name], reporting_params)).mappings().one()
                            assert result["avg_request_duration_ms"] == 10
                            assert result["requests"] == (9000 if name == "usage_by_agent" else 10000)
                            duration_plan = (
                                await connection.execute(
                                    sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(queries[name])),
                                    reporting_params,
                                )
                            ).scalar_one()[0]["Plan"]
                            assert all(
                                scan["Actual Rows"] * scan["Actual Loops"] == 0 for scan in ledger_scans(duration_plan)
                            ), (name, duration_plan)
            finally:
                await connection.execute(
                    sa.text(
                        "DROP TABLE IF EXISTS pg_temp.llm_usage_events, "
                        "pg_temp.llm_usage_adjustments, pg_temp.conversations"
                    )
                )
    finally:
        await db.close()
