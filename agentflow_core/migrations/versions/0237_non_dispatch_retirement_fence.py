"""Do not close tenant funding for proven non-dispatch retirement.

Replace the trigger function only. Existing recovery remains worker-owned;
deployment neither resets counters nor marks an unfinished rebuild active.
"""

from alembic import op

revision = "0237_non_dispatch_retirement"
down_revision = "0236_rejected_admission_usage"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION fence_legacy_funder_attempt() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NEW.phase='pre_dispatch' OR
                EXISTS(SELECT 1 FROM funder_attempt_bindings WHERE attempt_id=NEW.attempt_id) THEN
                RETURN NULL;
            END IF;
            -- The attempt lock serializes this transition against admission. Only
            -- an exact no-dispatch rejection with no prior transitions is exempt.
            -- Rejections after dispatch/unknown still change legacy exposure.
            IF TG_OP='UPDATE' AND OLD.phase='pre_dispatch' AND NEW.phase='rejected'
                AND EXISTS(SELECT 1 FROM provider_attempt_transitions t
                    WHERE t.attempt_id=NEW.attempt_id AND t.phase='rejected'
                      AND t.payload IN (
                        '{"reason":"admission_did_not_authorize_dispatch"}'::jsonb,
                        '{"reason":"user_admission_did_not_authorize_dispatch"}'::jsonb))
                AND NOT EXISTS(SELECT 1 FROM provider_attempt_transitions t
                    WHERE t.attempt_id=NEW.attempt_id AND t.phase<>'rejected') THEN
                RETURN NULL;
            END IF;
            UPDATE funder_authorities a SET legacy_revision=legacy_revision+1, legacy_dirty=true,
                status='rebuilding', reconciled_at=NULL
            WHERE a.track_legacy AND a.status<>'retired' AND a.tenant_name=NEW.tenant_name
                AND a.period_start=NEW.budget_period_start AND a.subject_key=NEW.budget_subject_key;
            RETURN NULL;
        END; $fn$;
    """)


def downgrade() -> None:
    # App rollback must not reintroduce tenant-wide outages from zero-exposure cleanup.
    pass
