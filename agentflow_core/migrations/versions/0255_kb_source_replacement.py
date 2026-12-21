"""Retain replacement intent until readable evidence publishes atomically.

Revision ID: 0255_kb_source_replacement
Revises: 0254_kb_database_icon
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0255_kb_source_replacement"
down_revision = "0254_kb_database_icon"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("kb_source_files", sa.Column("replaces_document_id", sa.String(255), nullable=True))
    op.add_column("kb_source_files", sa.Column("replaces_generation", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_check_constraint(
        "ck_kb_source_files_replacement",
        "kb_source_files",
        "(replaces_document_id IS NULL) = (replaces_generation IS NULL) "
        "AND (replaces_document_id IS NULL OR replaces_document_id <> document_id)",
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM kb_source_files "
                "WHERE replaces_document_id IS NOT NULL AND state <> 'removed')"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("cannot downgrade while retained sources have unresolved replacement intent")
    op.drop_constraint("ck_kb_source_files_replacement", "kb_source_files", type_="check")
    op.drop_column("kb_source_files", "replaces_generation")
    op.drop_column("kb_source_files", "replaces_document_id")
