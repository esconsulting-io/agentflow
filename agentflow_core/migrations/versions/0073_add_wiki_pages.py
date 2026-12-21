"""Add user-owned wiki pages.

Revision ID: 0073_add_wiki_pages
Revises: 0072_merge_conversation_prompt_heads
Create Date: 2026-05-24
"""

from alembic import op
import sqlalchemy as sa

revision = "0073_add_wiki_pages"
down_revision = "0072_merge_conversation_prompt_heads"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "wiki_pages",
        sa.Column("owner_user_id", sa.String(255), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("owner_user_id", "path", name="pk_wiki_pages_owner_path"),
    )


def downgrade() -> None:
    op.drop_table("wiki_pages")
