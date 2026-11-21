"""Drop the managed wiki table and its ``wiki`` scoped resource bindings.

No route, service, tool, prompt block or resolver reads ``managed_wiki_pages``, and the only writer of
``scoped_resource_bindings`` rows with ``resource_type = 'wiki'`` was the managed wiki save route.

``backward_compatible = False``: the previous release's managed wiki routes and scope archive guard query the table.

Revision ID: 0355_drop_managed_wiki_pages
Revises: 0354_drop_attachments_file_path
Create Date: 2026-11-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0355_drop_managed_wiki_pages"
down_revision = "0354_drop_attachments_file_path"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("DELETE FROM scoped_resource_bindings WHERE resource_type = 'wiki'"))
    op.drop_index("idx_managed_wiki_pages_visible_owner", table_name="managed_wiki_pages")
    op.drop_table("managed_wiki_pages")


def downgrade() -> None:
    # Dropped pages and deleted bindings are not restored; the table comes back empty.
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
