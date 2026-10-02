"""Add the personal wiki page history and trash table.

``wiki_page_versions`` holds the prior content of a personal wiki page each time it is deleted, replaced or edited,
written in the same transaction as that change, so the user can restore it. It is a side table rather than a
soft-delete column on ``wiki_pages``: ``path`` is part of that table's primary key, so a tombstoned row would block
re-creating the page at the same path.

The revision is numbered 0270 because 0250-0266 are already claimed by concurrent branches; it revises the current
head directly, so whichever lands second rebases its ``down_revision``.

Revision ID: 0270_wiki_page_versions
Revises: 0249_canonicalize_kb_resource_bindings
Create Date: 2026-10-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0270_wiki_page_versions"
down_revision = "0249_canonicalize_kb_resource_bindings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wiki_page_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("scope_partition_key", sa.Text(), nullable=False),
        sa.Column("path", sa.String(length=500), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("op", sa.String(length=16), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("agent_id", sa.String(length=255), nullable=True),
        sa.CheckConstraint("op IN ('deleted', 'replaced', 'edited')", name="ck_wiki_page_versions_op"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_wiki_page_versions_owner_partition_recorded",
        "wiki_page_versions",
        ["owner_user_id", "scope_partition_key", sa.text("recorded_at DESC")],
    )
    op.create_index(
        "idx_wiki_page_versions_owner_partition_path_recorded",
        "wiki_page_versions",
        ["owner_user_id", "scope_partition_key", "path", sa.text("recorded_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("idx_wiki_page_versions_owner_partition_path_recorded", table_name="wiki_page_versions")
    op.drop_index("idx_wiki_page_versions_owner_partition_recorded", table_name="wiki_page_versions")
    op.drop_table("wiki_page_versions")
