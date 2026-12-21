"""Add skill ownership marker and widen conversation part seq.

Revision ID: 0094_skill_ownership_and_bigint_part_seq
Revises: 0093_retire_legacy_automation_artifacts
Create Date: 2026-06-10
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0094_skill_ownership_and_bigint_part_seq"
down_revision = "0093_retire_legacy_automation_artifacts"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "skills",
        sa.Column("is_system_skill", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute("UPDATE skills SET is_system_skill = true WHERE created_by_user_id IS NULL")
    op.create_index("idx_skills_system_active", "skills", ["is_system_skill", "is_active"])

    op.alter_column(
        "conversations",
        "next_conversation_part_seq",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=False,
        postgresql_using="next_conversation_part_seq::bigint",
    )
    op.alter_column(
        "conversation_parts",
        "seq",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=False,
        postgresql_using="seq::bigint",
    )


def downgrade() -> None:
    op.alter_column(
        "conversation_parts",
        "seq",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=False,
        postgresql_using="seq::integer",
    )
    op.alter_column(
        "conversations",
        "next_conversation_part_seq",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=False,
        postgresql_using="next_conversation_part_seq::integer",
    )

    op.drop_index("idx_skills_system_active", table_name="skills")
    op.drop_column("skills", "is_system_skill")
