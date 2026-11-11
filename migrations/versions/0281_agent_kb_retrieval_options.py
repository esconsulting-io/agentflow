"""Persist agent-owned automatic KB retrieval settings.

Revision ID: 0281_agent_kb_retrieval_options
Revises: 0280_wiki_page_versions
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0281_agent_kb_retrieval_options"
down_revision = "0280_wiki_page_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("kb_retrieval_options", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("agents", "kb_retrieval_options")
