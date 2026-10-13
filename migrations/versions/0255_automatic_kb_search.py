"""Make automatic KB context retrieval an opt-in agent setting.

Revision ID: 0255_automatic_kb_search
Revises: 0254_skill_frontmatter
"""

from alembic import op
import sqlalchemy as sa

revision = "0255_automatic_kb_search"
down_revision = "0254_skill_frontmatter"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("automatic_kb_search", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("agents", "automatic_kb_search")
