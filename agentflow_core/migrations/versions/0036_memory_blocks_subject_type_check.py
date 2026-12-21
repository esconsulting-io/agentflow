"""Restrict memory_blocks.subject_type to known values.

Revision ID: 0036_memory_blocks_subject_type_check
Revises: 0035_conversation_source_id_backfill
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op

revision = "0036_memory_blocks_subject_type_check"
down_revision = "0035_conversation_source_id_backfill"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_check_constraint(
        "ck_memory_blocks_subject_type",
        "memory_blocks",
        "subject_type IN ('user', 'agent')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_memory_blocks_subject_type", "memory_blocks", type_="check")
