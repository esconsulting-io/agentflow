"""Drop the retired scheduled_wakeups subsystem.

Revision ID: 0167_drop_scheduled_wakeups
Revises: 0164_conversation_total_cost
Create Date: 2026-07-29
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0167_drop_scheduled_wakeups"
down_revision = "0164_conversation_total_cost"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_table("scheduled_wakeups")


def downgrade() -> None:
    op.create_table(
        "scheduled_wakeups",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("tool_call_id", sa.String(length=255), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("scheduled_seconds", sa.Integer(), nullable=False),
        sa.Column("run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=50), server_default=sa.text("'scheduled'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("funding_policy", sa.String(length=16), server_default=sa.text("'system'"), nullable=False),
        sa.Column("principal_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint(
            "status IN ('scheduled', 'processing', 'completed', 'failed', 'cancelled')",
            name="check_scheduled_wakeups_status",
        ),
        sa.CheckConstraint(
            "scheduled_seconds >= 1",
            name="check_scheduled_wakeups_scheduled_seconds_positive",
        ),
        sa.CheckConstraint("attempts >= 0", name="check_scheduled_wakeups_attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="check_scheduled_wakeups_max_attempts_positive"),
        sa.CheckConstraint(
            "(funding_policy = 'system' AND principal_snapshot IS NULL) OR "
            "(funding_policy = 'principal' AND principal_snapshot IS NOT NULL)",
            name="ck_scheduled_wakeups_funding_principal",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name="fk_scheduled_wakeups_conversation",
            ondelete="CASCADE",
        ),
    )
    op.create_index("idx_scheduled_wakeups_due", "scheduled_wakeups", ["status", "run_at"])
    op.create_index(
        "idx_scheduled_wakeups_processing_claimed",
        "scheduled_wakeups",
        ["status", "claimed_at"],
    )
    op.create_index(
        "idx_scheduled_wakeups_conversation",
        "scheduled_wakeups",
        ["conversation_id"],
    )
