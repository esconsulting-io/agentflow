"""Add Prompt Builder legacy authority transition records.

Revision ID: 0132_prompt_authority_imports
Revises: 0131_prompt_builder_authoring
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0132_prompt_authority_imports"
down_revision = "0131_prompt_builder_authoring"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("prompt_blocks", sa.Column("origin_key", sa.String(length=255), nullable=True))
    op.create_index(
        "uq_prompt_blocks_active_owner_origin",
        "prompt_blocks",
        ["owner_agent_id", "origin_key"],
        unique=True,
        postgresql_where=sa.text("is_active IS TRUE AND owner_agent_id IS NOT NULL AND origin_key IS NOT NULL"),
    )
    op.create_table(
        "prompt_legacy_dispositions",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("agent_id", sa.String(length=255), nullable=False),
        sa.Column("source_kind", sa.String(length=64), nullable=False),
        sa.Column("source_user_id", sa.String(length=255), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("disposition", sa.String(length=32), server_default="archived", nullable=False),
        sa.Column("imported_block_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "source_kind IN ("
            "'agent_system_prompt', 'agent_custom_instructions', "
            "'tenant_prompt_config', 'user_prompt_config'"
            ")",
            name="ck_prompt_legacy_dispositions_source_kind",
        ),
        sa.CheckConstraint(
            "disposition IN ('archived', 'materialized', 'skipped')",
            name="ck_prompt_legacy_dispositions_disposition",
        ),
    )
    op.create_index("idx_prompt_legacy_dispositions_agent", "prompt_legacy_dispositions", ["agent_id"])
    op.create_index(
        "uq_prompt_legacy_dispositions_source_null",
        "prompt_legacy_dispositions",
        ["agent_id", "source_kind"],
        unique=True,
        postgresql_where=sa.text("source_user_id IS NULL"),
    )
    op.create_index(
        "uq_prompt_legacy_dispositions_source_present",
        "prompt_legacy_dispositions",
        ["agent_id", "source_kind", "source_user_id"],
        unique=True,
        postgresql_where=sa.text("source_user_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM prompt_legacy_dispositions) THEN
                    RAISE EXCEPTION
                        'Cannot downgrade while Prompt Builder legacy disposition records exist';
                END IF;
            END $$
            """
        )
    )
    op.drop_index("uq_prompt_legacy_dispositions_source_present", table_name="prompt_legacy_dispositions")
    op.drop_index("uq_prompt_legacy_dispositions_source_null", table_name="prompt_legacy_dispositions")
    op.drop_index("idx_prompt_legacy_dispositions_agent", table_name="prompt_legacy_dispositions")
    op.drop_table("prompt_legacy_dispositions")
    op.drop_index("uq_prompt_blocks_active_owner_origin", table_name="prompt_blocks")
    op.drop_column("prompt_blocks", "origin_key")
