"""Enforce case-insensitive unique agent names.

Revision ID: 0006_agents_name_ci_unique
Revises: 0005_conversation_next_seq
Create Date: 2026-02-20
"""

from alembic import op
import sqlalchemy as sa

revision = "0006_agents_name_ci_unique"
down_revision = "0005_conversation_next_seq"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_index(
        "uq_agents_name_ci",
        "agents",
        [sa.text("lower(name)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_agents_name_ci", table_name="agents")
