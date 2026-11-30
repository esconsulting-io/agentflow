"""Retain opt-in foreground approval handoff checkpoints without changing old waits."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0413_foreground_approval_checkpoint"
down_revision = "0412_evaluation_judge_reviews"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "approval_dispatch_waits",
        sa.Column("protocol", sa.String(32), nullable=False, server_default="background_v1"),
    )
    op.create_check_constraint(
        "approval_dispatch_wait_protocol",
        "approval_dispatch_waits",
        "protocol IN ('background_v1','foreground_v1')",
    )
    op.create_table(
        "foreground_approval_checkpoints",
        sa.Column(
            "job_id", sa.String(), sa.ForeignKey("approval_dispatch_waits.job_id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "run_id",
            sa.String(255),
            sa.ForeignKey("conversation_runs.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("checkpoint", JSONB(), nullable=False),
        sa.Column("original_writer", JSONB(), nullable=False),
        sa.Column("parked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("jsonb_typeof(checkpoint)='object'", name="foreground_approval_checkpoint_object"),
        sa.CheckConstraint("jsonb_typeof(original_writer)='object'", name="foreground_approval_original_writer_object"),
    )


def downgrade() -> None:
    raise RuntimeError("Drain foreground approval handoffs with compatible workers; retain their checkpoint evidence")
