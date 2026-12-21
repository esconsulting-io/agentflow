"""Add tenant-wide knowledge-base availability.

Revision ID: 0145_knowledge_base_availability
Revises: 0144_constrain_mention_triggers
"""

from alembic import op
import sqlalchemy as sa

revision = "0145_knowledge_base_availability"
down_revision = "0144_constrain_mention_triggers"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column("available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.create_index(
        "idx_knowledge_bases_available_active",
        "knowledge_bases",
        ["available", "is_active"],
    )


def downgrade() -> None:
    op.drop_index("idx_knowledge_bases_available_active", table_name="knowledge_bases")
    op.drop_column("knowledge_bases", "available")
