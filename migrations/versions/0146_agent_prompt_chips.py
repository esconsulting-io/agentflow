"""Add nullable per-agent prompt chip overrides.

Revision ID: 0146_agent_prompt_chips
Revises: 0145_knowledge_base_availability
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0146_agent_prompt_chips"
down_revision = "0145_knowledge_base_availability"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "prompt_chips",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "prompt_chips")
