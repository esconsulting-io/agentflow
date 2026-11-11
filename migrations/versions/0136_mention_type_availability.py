"""Add tenant-wide mention type availability settings.

Revision ID: 0136_mention_type_availability
Revises: 0135_drop_legacy_prompt_authority
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0136_mention_type_availability"
down_revision = "0135_drop_legacy_prompt_authority"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "mention_type_availability",
        sa.Column("mention_type_key", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "mention_type_key ~ '^[a-z0-9_]+$'",
            name="check_mention_type_availability_key",
        ),
        sa.PrimaryKeyConstraint("mention_type_key"),
    )
    op.execute(
        """
        INSERT INTO mention_type_availability (mention_type_key, enabled)
        SELECT key, false
        FROM mention_types
        WHERE is_enabled = false
          AND is_active = true
        """
    )
    op.drop_column("mention_types", "is_enabled")


def downgrade() -> None:
    op.add_column(
        "mention_types",
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.execute(
        """
        UPDATE mention_types
        SET is_enabled = mention_type_availability.enabled
        FROM mention_type_availability
        WHERE mention_types.key = mention_type_availability.mention_type_key
          AND mention_types.is_active = true
        """
    )
    op.drop_table("mention_type_availability")
