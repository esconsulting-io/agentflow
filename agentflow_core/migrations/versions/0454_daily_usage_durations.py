"""Collect duration sums and sample counts alongside daily Usage totals."""

from alembic import op

revision = "0454_daily_usage_durations"
down_revision = "0453_resource_author"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("""
        ALTER TABLE usage_summary_daily
        ADD COLUMN duration_sum_ms bigint,
        ADD COLUMN duration_samples bigint
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE usage_summary_daily DROP COLUMN duration_sum_ms, DROP COLUMN duration_samples")
