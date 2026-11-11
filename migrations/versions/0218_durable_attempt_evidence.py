"""Retain tenant-local attempt evidence independently of transient delivery jobs.

Additive empty tables only: no history scan, backfill, partition DDL or authority
switch. Old releases keep their existing outbox path. Rollback retains evidence.
"""

from alembic import op

revision = "0218_durable_attempt_evidence"
down_revision = "0217_hourly_scoped_reporting"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS provider_attempt_evidence (
            attempt_id UUID PRIMARY KEY,
            tenant_name TEXT NOT NULL CHECK (tenant_name <> '' AND tenant_name = btrim(tenant_name)),
            usage_event_key TEXT NOT NULL UNIQUE CHECK (usage_event_key <> ''),
            created_at TIMESTAMPTZ NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN ('pre_dispatch', 'dispatchable', 'unknown', 'settled', 'rejected')),
            provider TEXT NOT NULL,
            model_name TEXT NOT NULL,
            budget_provider TEXT,
            budget_subject_key TEXT,
            attribution_subject_key TEXT,
            budget_period_start DATE NOT NULL,
            reserved_ceiling_usd NUMERIC CHECK (
                reserved_ceiling_usd >= 0 AND reserved_ceiling_usd < 'Infinity'::numeric
            ),
            evidence JSONB NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
            evidence_digest TEXT NOT NULL CHECK (evidence_digest ~ '^[0-9a-f]{64}$')
        );
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS provider_attempt_evidence_open_idx
            ON provider_attempt_evidence(tenant_name, created_at, attempt_id)
            WHERE phase IN ('pre_dispatch', 'dispatchable', 'unknown');
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS provider_attempt_evidence_funder_idx
            ON provider_attempt_evidence(tenant_name, budget_subject_key, budget_period_start, attempt_id);
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS provider_attempt_transitions (
            attempt_id UUID NOT NULL REFERENCES provider_attempt_evidence(attempt_id) ON DELETE RESTRICT,
            phase TEXT NOT NULL CHECK (phase IN ('dispatchable', 'unknown', 'settled', 'rejected')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            PRIMARY KEY (attempt_id, phase)
        );
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION protect_provider_attempt_evidence() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_OP = 'DELETE' OR (to_jsonb(NEW) - 'phase') IS DISTINCT FROM (to_jsonb(OLD) - 'phase') THEN
                RAISE EXCEPTION 'Provider attempt evidence is immutable' USING ERRCODE = '55000';
            END IF;
            IF NEW.phase IS DISTINCT FROM OLD.phase AND NOT (
                (OLD.phase = 'pre_dispatch' AND NEW.phase IN ('dispatchable', 'rejected')) OR
                (OLD.phase = 'dispatchable' AND NEW.phase IN ('unknown', 'settled', 'rejected')) OR
                (OLD.phase = 'unknown' AND NEW.phase IN ('settled', 'rejected'))
            ) THEN
                RAISE EXCEPTION 'Invalid provider attempt transition' USING ERRCODE = '23514';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM provider_attempt_transitions WHERE attempt_id = NEW.attempt_id AND phase = NEW.phase
            ) THEN
                RAISE EXCEPTION 'Provider attempt transition evidence is required' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $fn$;
    """)
    op.execute("DROP TRIGGER IF EXISTS provider_attempt_evidence_immutable ON provider_attempt_evidence")
    op.execute("""
        CREATE TRIGGER provider_attempt_evidence_immutable BEFORE UPDATE OR DELETE ON provider_attempt_evidence
            FOR EACH ROW EXECUTE FUNCTION protect_provider_attempt_evidence();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_provider_attempt_transition_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            RAISE EXCEPTION 'Provider attempt transitions are append-only' USING ERRCODE = '55000';
        END;
        $fn$;
    """)
    op.execute("DROP TRIGGER IF EXISTS provider_attempt_transitions_immutable ON provider_attempt_transitions")
    op.execute("""
        CREATE TRIGGER provider_attempt_transitions_immutable BEFORE UPDATE OR DELETE ON provider_attempt_transitions
            FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation();
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Application rollback is supported; deleting captured evidence is not.
    pass
