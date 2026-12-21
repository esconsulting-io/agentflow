"""Durable cap-change delivery, without altering financial history or activating admission."""

from alembic import op

revision = "0224_funder_policy_changes"
down_revision = "0223_merge_recovery_reconciliation"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("ALTER TABLE funder_authorities ADD COLUMN reconciled_at TIMESTAMPTZ")
    op.execute("""
        ALTER TABLE funder_authorities ADD COLUMN policy_template_id TEXT NOT NULL DEFAULT 'default',
            ADD COLUMN has_cap_override BOOLEAN NOT NULL DEFAULT false
    """)
    op.execute("""
        CREATE INDEX funder_authorities_template_idx ON funder_authorities(policy_template_id,period_start)
            WHERE NOT has_cap_override AND status<>'retired'
    """)
    op.execute("""
        CREATE TABLE funder_policy_changes (
            change_id UUID PRIMARY KEY,
            subject_key TEXT NOT NULL,
            period_start DATE NOT NULL,
            generation UUID NOT NULL,
            epoch BIGINT NOT NULL CHECK(epoch > 0 AND epoch <= 9007199254740991),
            previous_digest TEXT NOT NULL CHECK(previous_digest ~ '^[0-9a-f]{64}$'),
            previous_cap_usd NUMERIC NOT NULL CHECK(previous_cap_usd >= 0
                AND previous_cap_usd <= 90071992.54740991 AND previous_cap_usd = trunc(previous_cap_usd,8)),
            target_digest TEXT NOT NULL CHECK(target_digest ~ '^[0-9a-f]{64}$' AND target_digest <> previous_digest),
            target_cap_usd NUMERIC NOT NULL CHECK(target_cap_usd >= 0
                AND target_cap_usd <= 90071992.54740991 AND target_cap_usd = trunc(target_cap_usd,8)),
            actor TEXT NOT NULL CHECK(actor <> '' AND actor = btrim(actor)),
            reason TEXT NOT NULL CHECK(reason <> '' AND reason = btrim(reason)),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            next_retry_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            applied_at TIMESTAMPTZ,
            FOREIGN KEY(subject_key, period_start) REFERENCES funder_authorities ON DELETE RESTRICT,
            UNIQUE(subject_key, period_start, epoch)
        )
    """)
    op.execute("""
        CREATE INDEX funder_policy_changes_due_idx ON funder_policy_changes(next_retry_at, change_id)
        WHERE applied_at IS NULL
    """)
    op.execute("""
        CREATE FUNCTION protect_funder_policy_change() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_OP='DELETE' OR (to_jsonb(NEW)-ARRAY['applied_at','next_retry_at'])
                IS DISTINCT FROM (to_jsonb(OLD)-ARRAY['applied_at','next_retry_at'])
                OR (OLD.applied_at IS NOT NULL AND NEW.applied_at IS DISTINCT FROM OLD.applied_at) THEN
                RAISE EXCEPTION 'Funder policy change is immutable' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END; $fn$;
    """)
    op.execute("""
        CREATE TRIGGER funder_policy_change_immutable BEFORE UPDATE OR DELETE ON funder_policy_changes
            FOR EACH ROW EXECUTE FUNCTION protect_funder_policy_change();
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Rollback must preserve the retained authority handoff and its audit.
    pass
