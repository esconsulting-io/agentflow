"""Prevent self-referential agent relationships.

Revision ID: 032_no_self_ref
Revises: 031_drop_agent_type
Create Date: 2026-01-24

This adds a CHECK constraint to prevent agents from being their own parent,
which would cause infinite recursion during agent loading.
"""

from alembic import op

revision = "032_no_self_ref"
down_revision = "031_drop_agent_type"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add CHECK constraint to prevent self-referential relationships
    op.create_check_constraint(
        "no_self_reference",
        "agent_relationships",
        "parent_id != child_id"
    )


def downgrade() -> None:
    op.drop_constraint("no_self_reference", "agent_relationships", type_="check")
