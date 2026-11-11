"""Bounded forward-only topic collection cycles, without historical catch-up."""

from alembic import op

revision = "0323_topic_collection_cycles"
down_revision = "0322_repair_legacy_evaluation_conversation_access"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""ALTER TABLE conversation_topic_settings
        DROP COLUMN cadence,
        ADD COLUMN activity_start_at timestamptz NOT NULL DEFAULT now(),
        ADD COLUMN cycle_pending boolean NOT NULL DEFAULT false,
        ADD COLUMN run_token uuid,
        ADD COLUMN run_expires_at timestamptz,
        ADD CONSTRAINT topic_run_lease_pair CHECK ((run_token IS NULL) = (run_expires_at IS NULL))""")
    op.execute("""UPDATE scheduled_jobs SET schedule='*/5 * * * *',
        next_run_at=now() + interval '5 minutes', updated_at=now()
        WHERE job_type='conversation_topics'""")


def downgrade() -> None:
    # The old worker includes history. Disable it rather than silently violating the forward-only cutover.
    op.execute("UPDATE conversation_topic_settings SET enabled=false")
    op.execute("""ALTER TABLE conversation_topic_settings
        DROP CONSTRAINT topic_run_lease_pair,
        ADD COLUMN cadence text NOT NULL DEFAULT 'daily' CHECK (cadence IN ('daily','weekly')),
        DROP COLUMN run_expires_at, DROP COLUMN run_token,
        DROP COLUMN cycle_pending, DROP COLUMN activity_start_at""")

    op.execute("""UPDATE scheduled_jobs SET schedule='0 3 * * *',
        next_run_at=date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' + interval '1 day 3 hours',
        active=false, updated_at=now() WHERE job_type='conversation_topics'""")
