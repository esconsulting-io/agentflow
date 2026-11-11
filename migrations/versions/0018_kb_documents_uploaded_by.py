"""Add uploaded_by_user_id to kb_documents for per-document attribution.

Revision ID: 0018_kb_documents_uploaded_by
Revises: 0017_add_memory_blocks
Create Date: 2026-04-08
"""

from alembic import op
import sqlalchemy as sa

revision = "0018_kb_documents_uploaded_by"
down_revision = "0017_add_memory_blocks"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("kb_documents", sa.Column("uploaded_by_user_id", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("kb_documents", "uploaded_by_user_id")
