"""Add memory_blocks table for agent-maintained user memory.

Revision ID: 0017_add_memory_blocks
Revises: 0016_hnsw_index_tuning
Create Date: 2026-04-04
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0017_add_memory_blocks"
down_revision = "0016_hnsw_index_tuning"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "memory_blocks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("subject_type", sa.String(50), nullable=False),
        sa.Column("subject_id", sa.String(255), nullable=False),
        sa.Column("block_type", sa.String(100), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("owner_user_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "subject_type",
            "subject_id",
            "block_type",
            "owner_user_id",
            name="uq_memory_blocks_subject_block_owner",
        ),
    )
    op.create_index("idx_memory_blocks_owner_subject", "memory_blocks", ["owner_user_id", "subject_type"])


def downgrade() -> None:
    op.drop_index("idx_memory_blocks_owner_subject", table_name="memory_blocks")
    op.drop_table("memory_blocks")
