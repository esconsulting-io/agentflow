"""Audited unknown exposure, separate from measured usage and dispatch bindings.

No history is resolved by deployment. Old applications continue refusing unknown
history; rollback keeps the financial audit and holds intact.
"""

from alembic import op

revision = "0252_historical_exposure_holds"
down_revision = "0251_tenant_chat_settings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS historical_exposure_holds (
            attempt_id UUID PRIMARY KEY REFERENCES provider_attempt_evidence ON DELETE RESTRICT,
            tenant_name TEXT NOT NULL,
            environment TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            period_start DATE NOT NULL,
            generation UUID NOT NULL,
            evidence_digest TEXT NOT NULL CHECK(evidence_digest ~ '^[0-9a-f]{64}$'),
            exposure_usd NUMERIC NOT NULL CHECK(exposure_usd > 0 AND exposure_usd <= 90071992.54740991
                AND exposure_usd = trunc(exposure_usd, 8)),
            actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 512 AND actor = btrim(actor)),
            reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 512 AND reason = btrim(reason)),
            approval_reference TEXT NOT NULL CHECK(length(approval_reference) BETWEEN 1 AND 512
                AND approval_reference = btrim(approval_reference)),
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(subject_key,period_start) REFERENCES funder_authorities ON DELETE RESTRICT
        );
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS historical_exposure_scope_idx ON historical_exposure_holds(subject_key,period_start);
    """)
    op.execute("""
        ALTER TABLE funder_rebuild_runs
            ADD COLUMN IF NOT EXISTS legacy_reserved_usd NUMERIC NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS legacy_active_attempts INTEGER NOT NULL DEFAULT 0;
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_exposure_immutable BEFORE UPDATE OR DELETE ON historical_exposure_holds
            FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION retain_historical_exposure() RETURNS trigger LANGUAGE plpgsql AS $fn$
        DECLARE attempt provider_attempt_evidence; authority funder_authorities;
        BEGIN
            IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='agentflow_budget_recovery'
                AND pg_has_role(session_user,oid,'MEMBER')) THEN
                RAISE EXCEPTION 'Dedicated agentflow_budget_recovery role is required' USING ERRCODE='42501';
            END IF;
            SELECT * INTO attempt FROM provider_attempt_evidence WHERE attempt_id=NEW.attempt_id FOR UPDATE;
            SELECT * INTO authority FROM funder_authorities
                WHERE subject_key=NEW.subject_key AND period_start=NEW.period_start FOR UPDATE;
            IF authority.tenant_name IS DISTINCT FROM NEW.tenant_name
                OR authority.environment IS DISTINCT FROM NEW.environment
                OR authority.generation IS DISTINCT FROM NEW.generation
                OR NOT authority.track_legacy OR authority.status='retired'
                OR attempt.tenant_name IS DISTINCT FROM NEW.tenant_name
                OR attempt.evidence_digest IS DISTINCT FROM NEW.evidence_digest
                OR attempt.phase IS DISTINCT FROM 'unknown'
                OR coalesce(attempt.budget_period_start,
                    date_trunc('month',attempt.created_at AT TIME ZONE 'UTC')::date) IS DISTINCT FROM NEW.period_start
                OR (attempt.budget_subject_key=NEW.subject_key
                    OR (authority.include_unscoped AND attempt.budget_subject_key IS NULL)) IS NOT TRUE
                OR EXISTS(SELECT 1 FROM funder_attempt_bindings WHERE attempt_id=NEW.attempt_id)
                OR EXISTS(SELECT 1 FROM legacy_attempt_cutoff WHERE attempt_id=NEW.attempt_id)
                OR EXISTS(SELECT 1 FROM llm_usage_events WHERE provider_attempt_id=NEW.attempt_id) THEN
                RAISE EXCEPTION 'Historical exposure target changed or is ineligible' USING ERRCODE='55000';
            END IF;
            UPDATE funder_authorities SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
                WHERE subject_key=NEW.subject_key AND period_start=NEW.period_start;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_exposure_retained BEFORE INSERT ON historical_exposure_holds
            FOR EACH ROW EXECUTE FUNCTION retain_historical_exposure();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_historical_exposure_enrollment() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            PERFORM 1 FROM provider_attempt_evidence WHERE attempt_id=NEW.attempt_id FOR UPDATE;
            IF EXISTS(SELECT 1 FROM historical_exposure_holds WHERE attempt_id=NEW.attempt_id) THEN
                RAISE EXCEPTION 'Historical exposure cannot become a dispatch binding' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_exposure_no_enrollment BEFORE INSERT ON funder_attempt_bindings
            FOR EACH ROW EXECUTE FUNCTION reject_historical_exposure_enrollment();
    """)
    # The existing phase fence must include unscoped history too: a proven
    # terminal no-spend transition needs to release its retained hold on rebuild.
    # Keep the original no-dispatch retirement exemption, updating only its scope.
    # This migration owns its SQL rather than editing an already deployed migration.
    op.execute("""
        CREATE OR REPLACE FUNCTION fence_legacy_funder_attempt() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NEW.phase='pre_dispatch' OR
                EXISTS(SELECT 1 FROM funder_attempt_bindings WHERE attempt_id=NEW.attempt_id) THEN RETURN NULL; END IF;
            IF TG_OP='UPDATE' AND OLD.phase='pre_dispatch' AND NEW.phase='rejected'
                AND EXISTS(SELECT 1 FROM provider_attempt_transitions t WHERE t.attempt_id=NEW.attempt_id
                    AND t.phase='rejected' AND t.payload IN (
                        '{"reason":"admission_did_not_authorize_dispatch"}'::jsonb,
                        '{"reason":"user_admission_did_not_authorize_dispatch"}'::jsonb))
                AND NOT EXISTS(SELECT 1 FROM provider_attempt_transitions t
                    WHERE t.attempt_id=NEW.attempt_id AND t.phase<>'rejected') THEN RETURN NULL; END IF;
            UPDATE funder_authorities a SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
                WHERE a.track_legacy AND a.status<>'retired' AND a.tenant_name=NEW.tenant_name
                AND a.period_start=coalesce(NEW.budget_period_start,
                    date_trunc('month',NEW.created_at AT TIME ZONE 'UTC')::date)
                AND (a.subject_key=NEW.budget_subject_key OR (a.include_unscoped AND NEW.budget_subject_key IS NULL));
            RETURN NULL;
        END; $fn$;
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Never erase approved financial exposure/audit on application rollback.
    pass
