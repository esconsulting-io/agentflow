"""Add assistant feedback to conversation parts.

Revision ID: 0032_conversation_part_feedback
Revises: 0031_drop_dead_resource_config
Create Date: 2026-04-24
"""

from alembic import op
import sqlalchemy as sa

revision = "0032_conversation_part_feedback"
down_revision = "0031_drop_dead_resource_config"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("conversation_parts", sa.Column("feedback", sa.String(length=32), nullable=True))
    op.add_column("conversation_parts", sa.Column("feedback_updated_at", sa.DateTime(), nullable=True))
    # Existing rows receive NULL feedback; NOT VALID avoids scanning this hot
    # per-tenant table while still enforcing the constraint for future writes.
    op.execute(
        """
        ALTER TABLE conversation_parts
        ADD CONSTRAINT check_part_feedback
        CHECK (feedback IS NULL OR (part_type = 'agent' AND feedback IN ('thumbs_up', 'thumbs_down')))
        NOT VALID
        """
    )


def downgrade() -> None:
    op.drop_constraint("check_part_feedback", "conversation_parts", type_="check")
    op.drop_column("conversation_parts", "feedback_updated_at")
    op.drop_column("conversation_parts", "feedback")
