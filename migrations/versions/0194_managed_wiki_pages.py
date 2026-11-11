"""Add separately owned managed wiki pages.

Revision ID: 0194_managed_wiki_pages
Revises: 0193a_memory_scope_index
Create Date: 2026-08-12
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0194_managed_wiki_pages"
down_revision = "0193a_memory_scope_index"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "managed_wiki_pages",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("owner_scope_type", sa.Text(), nullable=False),
        sa.Column("owner_scope_id", sa.Text(), nullable=False),
        sa.Column("path", sa.String(length=500), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="draft", nullable=False),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'published')", name="ck_managed_wiki_pages_status"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "owner_scope_type",
            "owner_scope_id",
            "path",
            name="uq_managed_wiki_pages_owner_path",
        ),
    )
    op.create_index(
        "idx_managed_wiki_pages_visible_owner",
        "managed_wiki_pages",
        ["provider", "owner_scope_type", "owner_scope_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("idx_managed_wiki_pages_visible_owner", table_name="managed_wiki_pages")
    op.drop_table("managed_wiki_pages")
