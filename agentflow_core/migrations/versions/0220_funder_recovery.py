"""Tenant-local delivery and rebuild control, with no activation or history scan.

Only explicit operators provision authority. Existing accounting evidence stays
immutable; these rows are delivery/checkpoint metadata, not a second usage ledger.
"""

from alembic import op

revision = "0220_funder_recovery"
down_revision = "0219_usage_attempt_link"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE funder_authorities (
            subject_key TEXT NOT NULL CHECK(subject_key ~ '^[0-9a-f]{64}$'),
            period_start DATE NOT NULL CHECK(extract(day FROM period_start) = 1),
            tenant_name TEXT NOT NULL,
            environment TEXT NOT NULL,
            shard_key TEXT NOT NULL CHECK(shard_key ~ '^[0-9a-f]{64}$'),
            generation UUID NOT NULL,
            epoch BIGINT NOT NULL DEFAULT 0 CHECK(epoch >= 0),
            replay_cutoff BIGINT NOT NULL DEFAULT 0 CHECK(replay_cutoff >= 0),
            policy_digest TEXT NOT NULL CHECK(policy_digest ~ '^[0-9a-f]{64}$'),
            cap_usd NUMERIC NOT NULL CHECK(cap_usd >= 0 AND cap_usd <= 90071992.54740991
                AND cap_usd = trunc(cap_usd, 8)),
            status TEXT NOT NULL CHECK(status IN ('rebuilding', 'active', 'retired')),
            lease_token UUID,
            lease_until TIMESTAMPTZ,
            PRIMARY KEY(subject_key, period_start)
        );
    """)
    op.execute("""
        CREATE TABLE funder_attempt_bindings (
            attempt_id UUID PRIMARY KEY REFERENCES provider_attempt_evidence(attempt_id) ON DELETE RESTRICT,
            enrollment_order BIGSERIAL UNIQUE NOT NULL,
            subject_key TEXT NOT NULL,
            period_start DATE NOT NULL,
            generation UUID NOT NULL,
            evidence_digest TEXT NOT NULL CHECK(evidence_digest ~ '^[0-9a-f]{64}$'),
            ceiling_usd NUMERIC NOT NULL CHECK(ceiling_usd > 0 AND ceiling_usd <= 90071992.54740991
                AND ceiling_usd = trunc(ceiling_usd, 8)),
            FOREIGN KEY(subject_key, period_start) REFERENCES funder_authorities ON DELETE RESTRICT
        );
    """)
    op.execute("""
        CREATE INDEX funder_bindings_scope_idx ON funder_attempt_bindings(subject_key, period_start, enrollment_order);
    """)
    op.execute("""
        CREATE TABLE funder_delivery_events (
            event_id UUID PRIMARY KEY,
            sequence BIGSERIAL UNIQUE NOT NULL,
            attempt_id UUID NOT NULL REFERENCES funder_attempt_bindings(attempt_id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK(kind IN ('settle', 'release', 'correct')),
            transition_phase TEXT,
            adjustment_key TEXT REFERENCES llm_usage_adjustments(adjustment_key) ON DELETE RESTRICT,
            previous_digest TEXT CHECK(previous_digest ~ '^[0-9a-f]{64}$'),
            outcome_digest TEXT NOT NULL CHECK(outcome_digest ~ '^[0-9a-f]{64}$'),
            budget_charge_usd NUMERIC NOT NULL CHECK(budget_charge_usd >= 0
                AND budget_charge_usd <= 90071992.54740991 AND budget_charge_usd = trunc(budget_charge_usd, 8)),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            delivered_generation UUID,
            failures INTEGER NOT NULL DEFAULT 0 CHECK(failures >= 0),
            next_retry_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            claim_token UUID,
            claim_until TIMESTAMPTZ,
            FOREIGN KEY(attempt_id, transition_phase) REFERENCES provider_attempt_transitions(attempt_id, phase),
            UNIQUE(attempt_id, transition_phase), UNIQUE(adjustment_key),
            CHECK((kind = 'settle' AND transition_phase IS NOT NULL
                       AND transition_phase = 'settled' AND adjustment_key IS NULL
                       AND previous_digest IS NULL)
                OR (kind = 'release' AND transition_phase IS NOT NULL
                       AND transition_phase = 'rejected' AND adjustment_key IS NULL
                       AND previous_digest IS NULL AND budget_charge_usd = 0)
                OR (kind = 'correct' AND transition_phase IS NULL AND adjustment_key IS NOT NULL
                       AND previous_digest IS NOT NULL))
        );
    """)
    op.execute("""
        CREATE INDEX funder_delivery_attempt_idx ON funder_delivery_events(attempt_id, sequence DESC);
    """)
    op.execute("""
        CREATE INDEX funder_delivery_due_idx ON funder_delivery_events(next_retry_at, sequence)
            WHERE delivered_generation IS NULL;
    """)
    op.execute("""
        CREATE TABLE funder_rebuild_runs (
            run_id UUID PRIMARY KEY,
            subject_key TEXT NOT NULL,
            period_start DATE NOT NULL,
            epoch BIGINT NOT NULL,
            generation UUID NOT NULL,
            previous_generation UUID NOT NULL,
            actor TEXT NOT NULL CHECK(actor <> '' AND actor = btrim(actor)),
            reason TEXT NOT NULL CHECK(reason <> '' AND reason = btrim(reason)),
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            completed_at TIMESTAMPTZ,
            event_cutoff BIGINT NOT NULL,
            enrollment_cutoff BIGINT NOT NULL,
            checksum TEXT CHECK(checksum ~ '^[0-9a-f]{64}$'),
            settled_usd NUMERIC,
            reserved_usd NUMERIC,
            active_attempts INTEGER,
            checkpoint_cursor BIGINT NOT NULL DEFAULT 0,
            checkpoint_checksum TEXT,
            checkpoint_settled NUMERIC NOT NULL DEFAULT 0,
            checkpoint_reserved NUMERIC NOT NULL DEFAULT 0,
            checkpoint_active INTEGER NOT NULL DEFAULT 0,
            retired_binding_cursor BIGINT NOT NULL DEFAULT 0,
            retired_event_cursor BIGINT NOT NULL DEFAULT 0,
            retired_at TIMESTAMPTZ,
            FOREIGN KEY(subject_key, period_start) REFERENCES funder_authorities,
            UNIQUE(subject_key, period_start, epoch)
        );
    """)
    op.execute("""
        CREATE FUNCTION protect_funder_delivery_evidence() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_OP = 'DELETE' OR
                (to_jsonb(NEW) - ARRAY['delivered_generation','failures','next_retry_at','claim_token','claim_until'])
                IS DISTINCT FROM
                (to_jsonb(OLD) - ARRAY['delivered_generation','failures','next_retry_at','claim_token','claim_until'])
                THEN
                RAISE EXCEPTION 'Funder delivery evidence is immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_delivery_immutable BEFORE UPDATE OR DELETE ON funder_delivery_events
            FOR EACH ROW EXECUTE FUNCTION protect_funder_delivery_evidence();
    """)
    op.execute("""
        CREATE TRIGGER funder_bindings_immutable BEFORE UPDATE OR DELETE ON funder_attempt_bindings
            FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation();
    """)
    op.execute("""
        CREATE FUNCTION protect_funder_rebuild_audit() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_OP = 'DELETE' OR
                (to_jsonb(NEW) - ARRAY['completed_at','checksum','settled_usd','reserved_usd','active_attempts',
                    'checkpoint_cursor','checkpoint_checksum','checkpoint_settled','checkpoint_reserved','checkpoint_active',
                    'retired_binding_cursor','retired_event_cursor','retired_at'])
                IS DISTINCT FROM
                (to_jsonb(OLD) - ARRAY['completed_at','checksum','settled_usd','reserved_usd','active_attempts',
                    'checkpoint_cursor','checkpoint_checksum','checkpoint_settled','checkpoint_reserved','checkpoint_active',
                    'retired_binding_cursor','retired_event_cursor','retired_at'])
                OR (OLD.completed_at IS NOT NULL AND
                    (NEW.completed_at, NEW.checksum, NEW.settled_usd, NEW.reserved_usd, NEW.active_attempts)
                    IS DISTINCT FROM
                    (OLD.completed_at, OLD.checksum, OLD.settled_usd, OLD.reserved_usd, OLD.active_attempts)) THEN
                RAISE EXCEPTION 'Funder rebuild audit is immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_rebuild_audit_guard BEFORE UPDATE OR DELETE ON funder_rebuild_runs
            FOR EACH ROW EXECUTE FUNCTION protect_funder_rebuild_audit();
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Application rollback must not erase replay identities or financial audit.
    pass
