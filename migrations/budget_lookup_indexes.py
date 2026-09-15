"""Frozen index definitions shared by the partial-0231 recovery paths.

Build before 0231 takes its accounting-table locks. Concurrent builds survive a
later cutoff transaction failure; retries repair invalid indexes left by an
interrupted build. Already-migrated tenants reach this through 0232 instead.
"""

from alembic import op
import sqlalchemy as sa

INDEXES = {
    "llm_usage_events_attempt_idx": "(provider_attempt_id) WHERE provider_attempt_id IS NOT NULL",
    "llm_usage_events_legacy_month_idx": """(
        tenant_name,
        (coalesce(budget_period_start, date_trunc('month', created_at AT TIME ZONE 'UTC')::date)),
        budget_subject_key
    ) INCLUDE (id, total_cost_usd, provider_attempt_id, budget_period_start, created_at, user_id, principal_type)""",
}


def ensure_budget_lookup_indexes() -> None:
    for name, definition in INDEXES.items():
        valid = op.get_bind().scalar(
            sa.text("""
            SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
            WHERE i.indrelid='llm_usage_events'::regclass AND c.relname=:name
        """),
            {"name": name},
        )
        if valid is True:
            continue
        with op.get_context().autocommit_block():
            bind = op.get_bind()
            statement_timeout = bind.scalar(sa.text("SHOW statement_timeout"))
            lock_timeout = bind.scalar(sa.text("SHOW lock_timeout"))
            try:
                op.execute("SET statement_timeout = '5min'")
                op.execute("SET lock_timeout = '5s'")
                if valid is False:
                    op.execute(f"DROP INDEX CONCURRENTLY {name}")
                op.execute(f"CREATE INDEX CONCURRENTLY {name} ON llm_usage_events {definition}")
            finally:
                bind.execute(
                    sa.text("SELECT set_config('statement_timeout', :value, false)"), {"value": statement_timeout}
                )
                bind.execute(sa.text("SELECT set_config('lock_timeout', :value, false)"), {"value": lock_timeout})
