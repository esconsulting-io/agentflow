"""Asynchronous closed-day reporting cache, following immutable price evidence.

No historical data is aggregated by this migration. Capture appends independent
invalidation records; it never locks or increments a shared reporting bucket.
"""

from alembic import op

revision = "0216_daily_usage_reporting"
down_revision = ("0215_attempt_price_snapshots", "0214_agent_run_conversation_origin")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE usage_summary_state (
            tenant_name TEXT PRIMARY KEY,
            covered_before DATE NOT NULL
        );
        CREATE TABLE usage_summary_dirty (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_name TEXT NOT NULL,
            usage_day DATE NOT NULL
        );
        CREATE INDEX usage_summary_dirty_day_idx ON usage_summary_dirty(tenant_name, usage_day);
        CREATE TABLE usage_summary_daily (
            tenant_name TEXT NOT NULL,
            usage_day DATE NOT NULL,
            dimension TEXT NOT NULL CHECK (dimension IN ('total', 'model', 'user', 'agent')),
            provider TEXT, model_name TEXT, user_id TEXT, principal_type TEXT,
            agent_id TEXT, agent_name TEXT, conversation_id TEXT,
            is_embedding BOOLEAN NOT NULL,
            total_cost_usd NUMERIC NOT NULL,
            input_tokens NUMERIC NOT NULL, output_tokens NUMERIC NOT NULL,
            cached_tokens NUMERIC NOT NULL, cache_write_tokens NUMERIC NOT NULL,
            reasoning_tokens NUMERIC NOT NULL,
            requests BIGINT NOT NULL, failed_requests BIGINT NOT NULL,
            embedding_requests BIGINT NOT NULL, embedding_cost_usd NUMERIC NOT NULL
        );
        CREATE INDEX usage_summary_daily_read_idx
            ON usage_summary_daily(tenant_name, dimension, usage_day);
        CREATE FUNCTION invalidate_usage_summary() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_TABLE_NAME = 'llm_usage_adjustments' THEN
                INSERT INTO usage_summary_dirty(tenant_name, usage_day)
                SELECT tenant_name, (created_at AT TIME ZONE 'UTC')::date
                FROM llm_usage_events WHERE id = NEW.usage_event_id;
            ELSE
                IF TG_OP <> 'INSERT' THEN
                    INSERT INTO usage_summary_dirty(tenant_name, usage_day)
                    VALUES (OLD.tenant_name, (OLD.created_at AT TIME ZONE 'UTC')::date);
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    INSERT INTO usage_summary_dirty(tenant_name, usage_day)
                    VALUES (NEW.tenant_name, (NEW.created_at AT TIME ZONE 'UTC')::date);
                END IF;
            END IF;
            RETURN NULL;
        END;
        $fn$;
        CREATE TRIGGER llm_usage_summary_invalidate AFTER INSERT OR UPDATE OR DELETE
            ON llm_usage_events FOR EACH ROW EXECUTE FUNCTION invalidate_usage_summary();
        CREATE TRIGGER llm_adjustment_summary_invalidate AFTER INSERT
            ON llm_usage_adjustments FOR EACH ROW EXECUTE FUNCTION invalidate_usage_summary();
        CREATE FUNCTION truncate_usage_summary() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            TRUNCATE usage_summary_daily, usage_summary_dirty, usage_summary_state;
            RETURN NULL;
        END;
        $fn$;
        CREATE TRIGGER llm_usage_summary_truncate AFTER TRUNCATE
            ON llm_usage_events FOR EACH STATEMENT EXECUTE FUNCTION truncate_usage_summary();
    """)


def downgrade() -> None:
    # Only derivative caches are removed; immutable ledger evidence is retained.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TRIGGER llm_usage_summary_invalidate ON llm_usage_events")
    op.execute("DROP TRIGGER llm_adjustment_summary_invalidate ON llm_usage_adjustments")
    op.execute("DROP TRIGGER llm_usage_summary_truncate ON llm_usage_events")
    op.execute("DROP FUNCTION invalidate_usage_summary()")
    op.execute("DROP FUNCTION truncate_usage_summary()")
    op.execute("DROP TABLE usage_summary_daily, usage_summary_dirty, usage_summary_state")
