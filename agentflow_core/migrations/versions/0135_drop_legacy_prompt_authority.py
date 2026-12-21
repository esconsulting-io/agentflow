"""Drop the legacy prompt-authority schema (blocks-only prompts).

Removes the free-text agent prompt columns, the prompt-authority flag, the
prompt_blocks legacy import provenance, and the legacy disposition archive.
Every agent now resolves its prompt purely from Prompt Builder blocks.

This drop is irreversible for the data it removes, so it refuses to run while
any active agent still holds un-materialized legacy content. Materialize first
by running ``scripts/import_legacy_prompts.py --apply`` for every tenant (it
reuses the tested ``PromptAuthorityService.import_legacy`` transition to move
``system_prompt`` / ``custom_instructions`` into blocks and flip the agent to
``prompt_authority='blocks'``). Only inactive (soft-deleted) agents are exempt:
their prompts are not used at runtime and are intentionally discarded here.

Revision ID: 0135_drop_legacy_prompt_authority
Revises: 0134_collapse_artifact_canvas_display_mode
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0135_drop_legacy_prompt_authority"
down_revision = "0134_collapse_artifact_canvas_display_mode"
branch_labels = None
depends_on = None
backward_compatible = False


def _guard_no_unmaterialized_legacy_content() -> None:
    """Fail loudly if any active agent still carries legacy prompt content.

    ``import_legacy`` atomically nulls the free-text columns and flips authority
    to ``blocks``, so a surviving ``legacy`` authority or a non-null legacy
    column means that agent was never materialized. Dropping the columns now
    would silently lose its prompt, so we refuse the migration instead.
    """
    unmaterialized = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT count(*)
                FROM agents
                WHERE is_active = true
                  AND (
                      prompt_authority <> 'blocks'
                      OR system_prompt IS NOT NULL
                      OR custom_instructions IS NOT NULL
                  )
                """
            )
        )
        .scalar_one()
    )
    if unmaterialized:
        raise RuntimeError(
            f"Refusing to drop legacy prompt columns: {unmaterialized} active agent(s) still hold "
            "un-materialized legacy prompt content. Run scripts/import_legacy_prompts.py --apply for "
            "every tenant to move it into Prompt Builder blocks, then re-run this migration."
        )


def upgrade() -> None:
    _guard_no_unmaterialized_legacy_content()

    # Legacy disposition archive (created by 0132).
    op.drop_index("uq_prompt_legacy_dispositions_source_present", table_name="prompt_legacy_dispositions")
    op.drop_index("uq_prompt_legacy_dispositions_source_null", table_name="prompt_legacy_dispositions")
    op.drop_index("idx_prompt_legacy_dispositions_agent", table_name="prompt_legacy_dispositions")
    op.drop_table("prompt_legacy_dispositions")

    # prompt_blocks legacy import provenance.
    op.drop_index("uq_prompt_blocks_active_owner_origin", table_name="prompt_blocks")
    op.drop_column("prompt_blocks", "origin_key")

    # Agent prompt-authority flag and free-text prompt columns.
    op.drop_constraint("ck_agents_prompt_authority", "agents", type_="check")
    op.drop_column("agents", "prompt_authority")
    op.drop_column("agents", "system_prompt")
    op.drop_column("agents", "custom_instructions")


def downgrade() -> None:
    op.add_column("agents", sa.Column("custom_instructions", sa.Text(), nullable=True))
    op.add_column("agents", sa.Column("system_prompt", sa.Text(), nullable=True))
    op.add_column(
        "agents",
        sa.Column("prompt_authority", sa.String(length=16), server_default="legacy", nullable=False),
    )
    op.create_check_constraint(
        "ck_agents_prompt_authority",
        "agents",
        "prompt_authority IN ('legacy', 'blocks')",
    )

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
