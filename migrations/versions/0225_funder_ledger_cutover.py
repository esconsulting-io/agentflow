"""Fence historical ledger mutations during explicitly authorized funder cutover.

No history scan, Redis operation, or runtime activation occurs in this migration.
Historical ledger rows remain the accounting authority; rebuild audit retains
only the aggregate and revision used to publish a generation.
"""

from alembic import op

revision = "0225_funder_ledger_cutover"
down_revision = "0224_funder_policy_changes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        ALTER TABLE funder_authorities
            ADD COLUMN track_legacy BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN include_unscoped BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN legacy_revision BIGINT NOT NULL DEFAULT 0 CHECK(legacy_revision>=0),
            ADD COLUMN legacy_dirty BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN cap_scope_provider TEXT,
            ADD COLUMN cap_scope_type TEXT,
            ADD COLUMN cap_scope_id TEXT,
            ADD COLUMN unscoped_provider TEXT,
            ADD COLUMN rollover_checked_at TIMESTAMPTZ,
            ADD CONSTRAINT funder_cap_scope_complete CHECK (
                (cap_scope_provider IS NULL AND cap_scope_type IS NULL AND cap_scope_id IS NULL)
                OR (cap_scope_provider IS NOT NULL AND cap_scope_type IS NOT NULL AND cap_scope_id IS NOT NULL))
    """)
    op.execute("""
        ALTER TABLE funder_rebuild_runs
            ADD COLUMN legacy_revision BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN legacy_settled_usd NUMERIC NOT NULL DEFAULT 0,
            ADD COLUMN legacy_event_count BIGINT NOT NULL DEFAULT 0
    """)
    op.execute("""
        CREATE FUNCTION fence_legacy_funder_ledger() RETURNS trigger LANGUAGE plpgsql AS $fn$
        DECLARE row_value record;
        BEGIN
            IF TG_OP='DELETE' THEN row_value:=OLD; ELSE row_value:=NEW; END IF;
            IF EXISTS(SELECT 1 FROM funder_attempt_bindings WHERE attempt_id=row_value.provider_attempt_id) THEN
                RETURN NULL;
            END IF;
            UPDATE funder_authorities a SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
            WHERE a.track_legacy AND a.status<>'retired' AND a.tenant_name=row_value.tenant_name
                AND a.period_start=coalesce(row_value.budget_period_start,
                    date_trunc('month',row_value.created_at AT TIME ZONE 'UTC')::date)
                AND (a.subject_key=row_value.budget_subject_key
                    OR (a.include_unscoped AND row_value.budget_subject_key IS NULL));
            RETURN NULL;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_legacy_ledger_fence AFTER INSERT OR UPDATE OR DELETE ON llm_usage_events
            FOR EACH ROW EXECUTE FUNCTION fence_legacy_funder_ledger()
    """)
    op.execute("""
        CREATE FUNCTION fence_legacy_funder_adjustment() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            UPDATE funder_authorities a SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
            FROM llm_usage_events u WHERE u.id=NEW.usage_event_id AND a.track_legacy AND a.status<>'retired'
                AND a.tenant_name=u.tenant_name
                AND NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=u.provider_attempt_id)
                AND a.period_start=coalesce(u.budget_period_start,
                    date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)
                AND (a.subject_key=u.budget_subject_key OR (a.include_unscoped AND u.budget_subject_key IS NULL));
            RETURN NULL;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_legacy_adjustment_fence AFTER INSERT ON llm_usage_adjustments
            FOR EACH ROW EXECUTE FUNCTION fence_legacy_funder_adjustment()
    """)
    op.execute("""
        CREATE FUNCTION fence_legacy_funder_attempt() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NEW.phase='pre_dispatch' OR
                EXISTS(SELECT 1 FROM funder_attempt_bindings WHERE attempt_id=NEW.attempt_id) THEN
                RETURN NULL;
            END IF;
            UPDATE funder_authorities a SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
            WHERE a.track_legacy AND a.status<>'retired' AND a.tenant_name=NEW.tenant_name
                AND a.period_start=NEW.budget_period_start AND a.subject_key=NEW.budget_subject_key;
            RETURN NULL;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_legacy_attempt_fence AFTER INSERT OR UPDATE OF phase ON provider_attempt_evidence
            FOR EACH ROW EXECUTE FUNCTION fence_legacy_funder_attempt()
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Preserve financial fencing and the retained cutover audit on app rollback.
    pass
