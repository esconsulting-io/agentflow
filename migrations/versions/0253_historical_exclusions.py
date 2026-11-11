"""Audited exact-attempt exclusion accepts unreserved historical uncertainty."""

from alembic import op

revision = "0253_historical_exclusions"
down_revision = "0252_historical_exposure_holds"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS historical_exposure_exclusions (
            attempt_id UUID PRIMARY KEY REFERENCES provider_attempt_evidence ON DELETE RESTRICT,
            tenant_name TEXT NOT NULL, environment TEXT NOT NULL, subject_key TEXT NOT NULL,
            period_start DATE NOT NULL, generation UUID NOT NULL,
            evidence_digest TEXT NOT NULL CHECK(evidence_digest ~ '^[0-9a-f]{64}$'),
            actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 512 AND actor = btrim(actor)),
            reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 512 AND reason = btrim(reason)),
            approval_reference TEXT NOT NULL CHECK(length(approval_reference) BETWEEN 1 AND 512
                AND approval_reference = btrim(approval_reference)),
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(subject_key,period_start) REFERENCES funder_authorities ON DELETE RESTRICT
        );
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS historical_exclusion_scope_idx
            ON historical_exposure_exclusions(subject_key,period_start);
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_exclusion_immutable BEFORE UPDATE OR DELETE
            ON historical_exposure_exclusions FOR EACH ROW
            EXECUTE FUNCTION reject_provider_attempt_transition_mutation();

    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION exclude_historical_exposure() RETURNS trigger LANGUAGE plpgsql AS $fn$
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
        CREATE OR REPLACE TRIGGER historical_exposure_excluded BEFORE INSERT ON historical_exposure_exclusions
            FOR EACH ROW EXECUTE FUNCTION exclude_historical_exposure();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION fence_historical_treatment() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            PERFORM 1 FROM provider_attempt_evidence WHERE attempt_id=NEW.attempt_id FOR UPDATE;
            IF (TG_TABLE_NAME='historical_exposure_holds' AND EXISTS(
                    SELECT 1 FROM historical_exposure_exclusions WHERE attempt_id=NEW.attempt_id))
                OR (TG_TABLE_NAME='historical_exposure_exclusions' AND EXISTS(
                    SELECT 1 FROM historical_exposure_holds WHERE attempt_id=NEW.attempt_id)) THEN
                RAISE EXCEPTION 'Historical attempt already has a different exposure treatment' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_treatment_exclusive BEFORE INSERT ON historical_exposure_holds
            FOR EACH ROW EXECUTE FUNCTION fence_historical_treatment();
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER historical_treatment_exclusive BEFORE INSERT ON historical_exposure_exclusions
            FOR EACH ROW EXECUTE FUNCTION fence_historical_treatment();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_historical_exposure_enrollment() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            PERFORM 1 FROM provider_attempt_evidence WHERE attempt_id=NEW.attempt_id FOR UPDATE;
            IF EXISTS(SELECT 1 FROM historical_exposure_holds WHERE attempt_id=NEW.attempt_id)
                OR EXISTS(SELECT 1 FROM historical_exposure_exclusions WHERE attempt_id=NEW.attempt_id) THEN
                RAISE EXCEPTION 'Historical exposure cannot become a dispatch binding' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END; $fn$;

    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Application rollback preserves the immutable risk decision and original evidence.
    pass
