"""Add viewer-scoped monthly budget warning delivery state."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0272_budget_warning_deliveries"
down_revision = "0271_slack_user_self_linking"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "budget_warning_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("assistant_part_id", sa.String(length=255), nullable=False),
        sa.Column("root_call_id", sa.String(length=255), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("remaining_percent", sa.Numeric(5, 1), nullable=False),
        sa.Column("period_resets_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("scope IN ('user', 'tenant')", name="check_budget_warning_delivery_scope"),
        sa.CheckConstraint(
            "remaining_percent > 0 AND remaining_percent <= 100",
            name="check_budget_warning_remaining_percent",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["assistant_part_id"], ["conversation_parts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "scope",
            "period_start",
            name="uq_budget_warning_delivery_user_scope_period",
        ),
    )
    op.create_index(
        "idx_budget_warning_deliveries_viewer_conversation",
        "budget_warning_deliveries",
        ["user_id", "conversation_id", "assistant_part_id"],
    )
    op.create_index(
        "idx_budget_warning_deliveries_viewer_root_call",
        "budget_warning_deliveries",
        ["user_id", "conversation_id", "root_call_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_budget_warning_deliveries_viewer_root_call", table_name="budget_warning_deliveries")
    op.drop_index("idx_budget_warning_deliveries_viewer_conversation", table_name="budget_warning_deliveries")
    op.drop_table("budget_warning_deliveries")
