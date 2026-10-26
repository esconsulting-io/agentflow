"""Persist agent-owned automatic KB retrieval settings.

Revision ID: 0264_agent_kb_retrieval_options
Revises: 0263_agent_retrieval_mode
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0264_agent_kb_retrieval_options"
down_revision = "0263_agent_retrieval_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("kb_retrieval_options", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("agents", "kb_retrieval_options")
