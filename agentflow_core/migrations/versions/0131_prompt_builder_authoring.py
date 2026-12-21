"""Add durable Prompt Builder ownership and optimistic revisions.

Revision ID: 0131_prompt_builder_authoring
Revises: 0130_canonical_tool_source
Create Date: 2026-07-13
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0131_prompt_builder_authoring"
down_revision = "0130_canonical_tool_source"
branch_labels = None
depends_on = None
backward_compatible = False


# The ordered composition keeps the first occurrence of a name that appears in
# both legacy lists; duplicate ids would fail composition validation forever.
BACKFILL_BLOCK_IDS_SQL = """
UPDATE prompt_configs SET block_ids = COALESCE(
    (
        SELECT jsonb_agg(value ORDER BY first_ord)
        FROM (
            SELECT value, MIN(ord) AS first_ord
            FROM jsonb_array_elements(
                COALESCE(static_block_ids, '[]'::jsonb) || COALESCE(dynamic_block_ids, '[]'::jsonb)
            ) WITH ORDINALITY AS merged(value, ord)
            GROUP BY value
        ) deduped
    ),
    '[]'::jsonb
)
"""


def _validate_dynamic_prompt_block_bodies(bind) -> None:
    """Existing dynamic bodies become strict user templates; reject bad data at migrate time."""
    rows = bind.execute(
        sa.text(
            "SELECT id, name, body FROM prompt_blocks "
            "WHERE block_type = 'dynamic' AND body IS NOT NULL AND is_active IS TRUE"
        )
    ).fetchall()
    if not rows:
        return
    from framework.prompts.errors import PromptBlockContractError
    from framework.prompts.user_templates import validate_user_prompt_template

    failures = []
    for row_id, name, body in rows:
        try:
            validate_user_prompt_template(body)
        except PromptBlockContractError as exc:
            failures.append(f"{name} (id={row_id}): {exc}")
    if failures:
        raise RuntimeError(
            "Dynamic prompt block bodies are not valid user templates; fix these rows before migrating: "
            + "; ".join(failures)
        )


def upgrade() -> None:
    _validate_dynamic_prompt_block_bodies(op.get_bind())
    op.add_column(
        "agents",
        sa.Column("prompt_authority", sa.String(length=16), server_default="legacy", nullable=False),
    )
    op.create_check_constraint(
        "ck_agents_prompt_authority",
        "agents",
        "prompt_authority IN ('legacy', 'blocks')",
    )
    op.add_column(
        "prompt_configs",
        sa.Column("block_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )
    op.execute(sa.text(BACKFILL_BLOCK_IDS_SQL))
    op.drop_column("prompt_configs", "dynamic_block_ids")
    op.drop_column("prompt_configs", "static_block_ids")
    op.add_column(
        "prompt_configs",
        sa.Column("configuration_source", sa.String(length=32), server_default="system_default", nullable=False),
    )
    op.add_column(
        "prompt_configs",
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.execute(
        sa.text(
            "UPDATE prompt_configs SET configuration_source = "
            "CASE WHEN user_id IS NULL THEN 'system_default' ELSE 'user_override' END"
        )
    )
    op.create_check_constraint(
        "ck_prompt_configs_configuration_source",
        "prompt_configs",
        "configuration_source IN ('system_default', 'tenant_custom', 'user_override')",
    )
    op.create_check_constraint("ck_prompt_configs_revision_positive", "prompt_configs", "revision >= 1")

    op.add_column(
        "prompt_blocks",
        sa.Column("owner_agent_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "prompt_blocks",
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.create_foreign_key(
        "fk_prompt_blocks_owner_agent_id_agents",
        "prompt_blocks",
        "agents",
        ["owner_agent_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint("ck_prompt_blocks_revision_positive", "prompt_blocks", "revision >= 1")
    op.create_check_constraint(
        "ck_prompt_blocks_owner_agents_exclusive",
        "prompt_blocks",
        "owner_agent_id IS NULL OR agents = '[]'::jsonb",
    )
    op.drop_index("idx_prompt_blocks_active_name", table_name="prompt_blocks")
    op.create_index(
        "uq_prompt_blocks_active_shared_name",
        "prompt_blocks",
        ["name"],
        unique=True,
        postgresql_where=sa.text("is_active IS TRUE AND owner_agent_id IS NULL"),
    )
    op.create_index(
        "uq_prompt_blocks_active_owner_name",
        "prompt_blocks",
        ["owner_agent_id", "name"],
        unique=True,
        postgresql_where=sa.text("is_active IS TRUE AND owner_agent_id IS NOT NULL"),
    )
    op.create_index("idx_prompt_blocks_owner_agent_id", "prompt_blocks", ["owner_agent_id"])


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM prompt_blocks
                    WHERE owner_agent_id IS NOT NULL AND is_active IS TRUE
                ) THEN
                    RAISE EXCEPTION
                        'Cannot downgrade while active agent-owned prompt blocks exist; reset them to shared first';
                END IF;
            END $$
            """
        )
    )
    op.drop_index("idx_prompt_blocks_owner_agent_id", table_name="prompt_blocks")
    op.drop_index("uq_prompt_blocks_active_owner_name", table_name="prompt_blocks")
    op.drop_index("uq_prompt_blocks_active_shared_name", table_name="prompt_blocks")
    op.create_index(
        "idx_prompt_blocks_active_name",
        "prompt_blocks",
        ["name"],
        unique=True,
        postgresql_where=sa.text("is_active IS TRUE"),
    )
    op.drop_constraint("ck_prompt_blocks_owner_agents_exclusive", "prompt_blocks", type_="check")
    op.drop_constraint("ck_prompt_blocks_revision_positive", "prompt_blocks", type_="check")
    op.drop_constraint("fk_prompt_blocks_owner_agent_id_agents", "prompt_blocks", type_="foreignkey")
    op.drop_column("prompt_blocks", "revision")
    op.drop_column("prompt_blocks", "owner_agent_id")

    op.drop_constraint("ck_prompt_configs_revision_positive", "prompt_configs", type_="check")
    op.drop_constraint("ck_prompt_configs_configuration_source", "prompt_configs", type_="check")
    op.drop_column("prompt_configs", "revision")
    op.drop_column("prompt_configs", "configuration_source")
    op.add_column(
        "prompt_configs",
        sa.Column("static_block_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )
    op.add_column(
        "prompt_configs",
        sa.Column("dynamic_block_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM prompt_configs WHERE block_ids <> '[]'::jsonb) THEN
                    RAISE EXCEPTION
                        'Cannot downgrade populated ordered prompt configs because static/dynamic type is code-owned';
                END IF;
            END $$
            """
        )
    )
    op.drop_column("prompt_configs", "block_ids")

    op.drop_constraint("ck_agents_prompt_authority", "agents", type_="check")
    op.drop_column("agents", "prompt_authority")
