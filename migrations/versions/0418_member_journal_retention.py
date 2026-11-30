"""Track member journal completion without resetting prior funder cleanup receipts."""

from alembic import op

revision = "0418_member_journal_retention"
down_revision = "0417_recovery_trace_changes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("ALTER TABLE funder_period_retirements ADD COLUMN member_compacted_at timestamptz")
    with op.get_context().autocommit_block():
        op.execute("""
            CREATE INDEX CONCURRENTLY funder_period_member_pending_idx
            ON funder_period_retirements(started_at,run_id)
            WHERE completed_at IS NOT NULL AND member_compacted_at IS NULL
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS funder_period_member_pending_idx")
    op.execute("ALTER TABLE funder_period_retirements DROP COLUMN member_compacted_at")
