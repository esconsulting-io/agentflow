"""Accept unresolved legacy exposure once; preserve recorded spend and new attempts.

This audit cohort is a write-off of unknown exposure, not a fabricated terminal
outcome. Rows and existing receipts remain intact. Later real receipts still
invalidate/rebuild the legacy balance through the existing ledger triggers.
Only unbound unresolved attempts present at migration time qualify. No runtime
flag, repeated sweep, or age heuristic can exempt a subsequently created call.
"""

from alembic import op

revision = "0231_legacy_attempt_cutoff"
down_revision = "0230_archive_legacy_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        LOCK TABLE provider_attempt_evidence, funder_attempt_bindings, llm_usage_events
        IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        CREATE TABLE legacy_attempt_cutoff (
            attempt_id UUID PRIMARY KEY REFERENCES provider_attempt_evidence(attempt_id),
            accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            source_row JSONB NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO legacy_attempt_cutoff (attempt_id, source_row)
        SELECT p.attempt_id, to_jsonb(p)
        FROM provider_attempt_evidence p
        WHERE NOT EXISTS (SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=p.attempt_id)
          AND (p.phase IN ('dispatchable','unknown') OR
               (p.phase='settled' AND NOT EXISTS (
                   SELECT 1 FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id)))
    """)
    # No later caller can expand this cohort, remove an exemption, or enroll
    # the same attempt into the new lifecycle and count its receipt twice.
    op.execute("""
        CREATE TRIGGER legacy_attempt_cutoff_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON legacy_attempt_cutoff
        FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation()
    """)
    op.execute("""
        CREATE FUNCTION reject_legacy_attempt_enrollment() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF EXISTS (SELECT 1 FROM legacy_attempt_cutoff WHERE attempt_id=NEW.attempt_id) THEN
                RAISE EXCEPTION 'Legacy cutoff attempts cannot enter new funder accounting';
            END IF;
            RETURN NEW;
        END; $fn$
    """)
    op.execute("""
        CREATE TRIGGER reject_legacy_attempt_enrollment
        BEFORE INSERT OR UPDATE OF attempt_id ON funder_attempt_bindings
        FOR EACH ROW EXECUTE FUNCTION reject_legacy_attempt_enrollment()
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Keep the immutable historical decision on application rollback. Removing
    # it would re-close authorities and destroy the audit of accepted exposure.
    pass
