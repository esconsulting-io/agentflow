"""Legacy ownership stays private and scans the ledger a bounded number of times."""

from datetime import datetime
import json

import pytest
import sqlalchemy as sa

from agentflow_core.billing.scoped_usage_metrics import scope_usage_metrics_queries
from agentflow_core.budget.contributions import BudgetReportingEntitlement
from agentflow_core.budget.identity import canonical_budget_subject_key_for
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_legacy_ownership_plan_is_bounded_at_one_and_one_thousand_conversations(
    requires_database, record_testsuite_property
):
    subject = BudgetSubject(provider="test", subject_type="account", subject_id="selected")
    context = BudgetContext(provider="test", funder_subject=subject)
    partition = canonical_scope_partition(
        "test-tenant", [{"provider": "test", "scopeType": "account", "scopeId": "selected"}]
    )
    entitlement = BudgetReportingEntitlement.for_attribution_subjects(
        (subject,), conversation_scope_partition_keys=(partition,)
    )
    key = canonical_budget_subject_key_for(subject, context_provider="test")
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    try:
        async with db.engine.begin() as connection:
            # Session-local tables own all data and cannot touch a tenant's ledger.
            await connection.execute(
                sa.text("""
                CREATE TEMP TABLE conversations (
                    id text PRIMARY KEY, scope_partition_key text, created_at timestamp
                ) ON COMMIT DROP
            """)
            )
            await connection.execute(
                sa.text("""
                CREATE TEMP TABLE llm_usage_events (
                    id bigint PRIMARY KEY, tenant_name text, conversation_id text,
                    attribution_subject_key text, created_at timestamp
                ) ON COMMIT DROP
            """)
            )
            for table in ("conversation_parts", "conversation_runs"):
                await connection.execute(sa.text(f"CREATE TEMP TABLE {table} (conversation_id text) ON COMMIT DROP"))
            await connection.execute(sa.text("SET LOCAL max_parallel_workers_per_gather = 0"))
            await connection.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
            await connection.execute(
                sa.text("""
                INSERT INTO llm_usage_events
                SELECT n, 'test-tenant', 'legacy-' || ((n - 1) % 1000 + 1),
                    CASE WHEN (n - 1) % 1000 < 500 THEN :key ELSE 'other-account' END,
                    timestamp '2020-01-01'
                FROM generate_series(1, 1000000) n
            """),
                {"key": key},
            )
            # Historical mixed/unknown ownership must still veto a legacy chat.
            # Another tenant's event must not veto ownership in this tenant.
            await connection.execute(
                sa.text("""
                INSERT INTO llm_usage_events VALUES
                    (1000001, 'test-tenant', 'legacy-1', 'other-account', '2020-01-01'),
                    (1000002, 'test-tenant', 'legacy-2', NULL, '2020-01-01'),
                    (1000003, 'other-tenant', 'legacy-3', 'other-account', '2020-01-01')
            """)
            )
            await connection.execute(sa.text("ANALYZE llm_usage_events"))
            for size in (1, 1000):
                await connection.execute(sa.text("TRUNCATE conversations"))
                await connection.execute(
                    sa.text("""
                    INSERT INTO conversations
                    SELECT 'legacy-' || n, NULL, timestamp '2026-10-22'
                    FROM generate_series(1, :size) n
                """),
                    {"size": size},
                )
                await connection.execute(
                    sa.text("""
                    INSERT INTO conversations VALUES
                        ('empty-owned', :partition, '2026-10-22'),
                        ('empty-foreign', 'foreign-partition', '2026-10-22'),
                        ('empty-unknown', NULL, '2026-10-22')
                    """),
                    {"partition": partition},
                )
                await connection.execute(sa.text("ANALYZE conversations"))
                _, statement, params, _ = scope_usage_metrics_queries(
                    [
                        (
                            "count",
                            sa.text("SELECT count(*) FROM conversations WHERE created_at >= :since"),
                            {"tenant": "test-tenant", "since": datetime(2026, 10, 1)},
                            "one",
                        )
                    ],
                    entitlement,
                    context,
                )[0]
                assert (await connection.execute(statement, params)).scalar_one() == (1 if size == 1 else 499)
                plan = (
                    await connection.execute(sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(statement)), params)
                ).scalar_one()
                if isinstance(plan, str):
                    plan = json.loads(plan)

                def ledger_scans(node):
                    if node.get("Relation Name") == "llm_usage_events":
                        yield node
                    for child in node.get("Plans", []):
                        yield from ledger_scans(child)

                scans = list(ledger_scans(plan[0]["Plan"]))
                record_testsuite_property(f"plan_{size}_conversations", json.dumps(plan))
                # Catch repeated correlated ledger probes even on a fast machine.
                assert len(scans) == 1, plan
                assert scans[0]["Actual Loops"] == 1, plan
    finally:
        await db.close()
