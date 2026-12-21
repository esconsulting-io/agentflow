"""Hourly live-day buckets with immutable funding and attribution dimensions.

Only rebuildable reporting caches are invalidated. No ledger rewrite or backfill
runs in a migration. The worker must republish coverage before historical reads.
"""

from alembic import op

revision = "0217_hourly_scoped_reporting"
down_revision = "0216_daily_usage_reporting"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        TRUNCATE usage_summary_daily, usage_summary_dirty, usage_summary_state;
        ALTER TABLE usage_summary_daily
            DROP COLUMN conversation_id,
            ADD COLUMN projection_version SMALLINT NOT NULL DEFAULT 1,
            ADD COLUMN budget_subject_key TEXT,
            ADD COLUMN attribution_subject_key TEXT,
            ADD COLUMN attribution_provider TEXT,
            ADD COLUMN attribution_subject_type TEXT,
            ADD COLUMN attribution_subject_id TEXT,
            ADD COLUMN budget_reporting_lineage JSONB NOT NULL DEFAULT '[]'::jsonb;
        CREATE INDEX usage_summary_daily_scope_idx
            ON usage_summary_daily(tenant_name, attribution_subject_key, usage_day);
        CREATE INDEX usage_summary_daily_obsolete_idx
            ON usage_summary_daily(tenant_name, usage_day) WHERE projection_version <> 2;
        CREATE TABLE usage_summary_hourly (LIKE usage_summary_daily INCLUDING DEFAULTS INCLUDING CONSTRAINTS);
        ALTER TABLE usage_summary_hourly ADD COLUMN usage_hour TIMESTAMPTZ NOT NULL;
        CREATE INDEX usage_summary_hourly_read_idx ON usage_summary_hourly(tenant_name, usage_hour);
        CREATE INDEX usage_summary_hourly_scope_idx
            ON usage_summary_hourly(tenant_name, attribution_subject_key, usage_hour);
        CREATE TABLE usage_summary_hour_state (
            tenant_name TEXT PRIMARY KEY,
            covered_before TIMESTAMPTZ NOT NULL
        );
        ALTER TABLE usage_summary_dirty ADD COLUMN usage_hour TIMESTAMPTZ NOT NULL;
        CREATE INDEX usage_summary_dirty_hour_idx ON usage_summary_dirty(tenant_name, usage_hour);
        CREATE OR REPLACE FUNCTION invalidate_usage_summary() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_TABLE_NAME = 'llm_usage_adjustments' THEN
                INSERT INTO usage_summary_dirty(tenant_name, usage_day, usage_hour)
                SELECT tenant_name, (created_at AT TIME ZONE 'UTC')::date,
                       date_trunc('hour', created_at, 'UTC')
                FROM llm_usage_events WHERE id = NEW.usage_event_id;
            ELSE
                IF TG_OP <> 'INSERT' THEN
                    INSERT INTO usage_summary_dirty(tenant_name, usage_day, usage_hour)
                    VALUES (OLD.tenant_name, (OLD.created_at AT TIME ZONE 'UTC')::date,
                            date_trunc('hour', OLD.created_at, 'UTC'));
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    INSERT INTO usage_summary_dirty(tenant_name, usage_day, usage_hour)
                    VALUES (NEW.tenant_name, (NEW.created_at AT TIME ZONE 'UTC')::date,
                            date_trunc('hour', NEW.created_at, 'UTC'));
                END IF;
            END IF;
            RETURN NULL;
        END;
        $fn$;
        CREATE OR REPLACE FUNCTION truncate_usage_summary() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            TRUNCATE usage_summary_daily, usage_summary_dirty, usage_summary_state,
                     usage_summary_hourly, usage_summary_hour_state;
            RETURN NULL;
        END;
        $fn$;
    """)


def downgrade() -> None:
    raise RuntimeError("Reporting cache schema is forward-only; retain 0217 when rolling back application code.")
