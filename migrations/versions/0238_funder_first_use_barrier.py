"""Serialize first-use enrollment with evidence creation for that funding pool only."""

from alembic import op

revision = "0238_funder_first_use_barrier"
down_revision = "0237_non_dispatch_retirement"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE FUNCTION lock_funder_first_use(tenant TEXT, subject TEXT, period DATE, exclusive BOOLEAN)
        RETURNS void LANGUAGE plpgsql AS $fn$
        DECLARE lock_key BIGINT;
        BEGIN
            lock_key := hashtextextended('funder-first-use:' || tenant || ':' ||
                coalesce(subject, 'unscoped') || ':' || to_char(period, 'YYYY-MM-DD'), 0);
            IF exclusive THEN PERFORM pg_advisory_xact_lock(lock_key);
            ELSE PERFORM pg_advisory_xact_lock_shared(lock_key); END IF;
        END; $fn$;
    """)
    op.execute("""
        CREATE FUNCTION fence_funder_first_use() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            PERFORM lock_funder_first_use(NEW.tenant_name, NEW.budget_subject_key,
                coalesce(NEW.budget_period_start,
                    date_trunc('month', NEW.created_at AT TIME ZONE 'UTC')::date), false);
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_first_attempt BEFORE INSERT ON provider_attempt_evidence
            FOR EACH ROW EXECUTE FUNCTION fence_funder_first_use();
    """)
    op.execute("""
        CREATE TRIGGER funder_first_usage BEFORE INSERT ON llm_usage_events
            FOR EACH ROW EXECUTE FUNCTION fence_funder_first_use();
    """)


def downgrade() -> None:
    # Retain the insertion barrier on app rollback; it does not activate budgets.
    pass
