"""Preserve synthetic non-dispatch receipts retired by the normal outbox worker.

Schema only: no queue scan, historical rewrite, or activation during deployment.
"""

from alembic import op

revision = "0236_rejected_admission_usage"
down_revision = "0235_legacy_estimate_conflicts"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS rejected_admission_usage_archive (
            usage_event_key TEXT NOT NULL,
            usage_event_digest TEXT NOT NULL,
            attempt_id UUID NOT NULL REFERENCES provider_attempt_evidence(attempt_id),
            payload JSONB NOT NULL,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (usage_event_key, usage_event_digest)
        )
    """)
    op.execute("DROP TRIGGER IF EXISTS rejected_admission_usage_immutable ON rejected_admission_usage_archive")
    op.execute("""
        CREATE TRIGGER rejected_admission_usage_immutable
        BEFORE UPDATE OR DELETE ON rejected_admission_usage_archive
        FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation()
    """)


def downgrade() -> None:
    # Preserve evidence across an application rollback; never requeue a receipt
    # whose provider was provably not dispatched.
    pass
