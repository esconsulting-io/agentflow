"""Mention type availability is the ``available`` column."""

from alembic import op

revision = "0328_mention_type_available"
down_revision = "0327_skill_guardrail_available"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.alter_column("mention_type_availability", "enabled", new_column_name="available")


def downgrade() -> None:
    op.alter_column("mention_type_availability", "available", new_column_name="enabled")
