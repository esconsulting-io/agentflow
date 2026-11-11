"""Split prompt config block selections into static and dynamic lists.

Revision ID: 0071_prompt_config_static_dynamic_split
Revises: 0070_tenant_agent_display_names
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0071_prompt_config_static_dynamic_split"
down_revision = "0070_tenant_agent_display_names"
branch_labels = None
depends_on = None
backward_compatible = False

_CONFIGURABLE_DYNAMIC_BLOCK_IDS = (
    "available_artifacts",
    "available_knowledge_bases",
    "available_skills",
    "company_context",
)


def _dynamic_block_array_sql() -> str:
    values = ", ".join(f"'{block_id}'" for block_id in _CONFIGURABLE_DYNAMIC_BLOCK_IDS)
    return f"ARRAY[{values}]"


def upgrade() -> None:
    op.add_column(
        "prompt_configs",
        sa.Column(
            "static_block_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "prompt_configs",
        sa.Column(
            "dynamic_block_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    dynamic_block_ids = _dynamic_block_array_sql()
    op.execute(
        sa.text(
            f"""
            WITH split_legacy AS (
                SELECT
                    pc.id,
                    COALESCE(
                        (
                            SELECT jsonb_agg(block_id ORDER BY ord)
                            FROM (
                                SELECT block_id, ord
                                FROM jsonb_array_elements_text(
                                    CASE
                                        WHEN jsonb_typeof(pc.block_ids) = 'array' THEN pc.block_ids
                                        ELSE '[]'::jsonb
                                    END
                                ) WITH ORDINALITY AS legacy(block_id, ord)
                                WHERE block_id <> ALL({dynamic_block_ids})
                                UNION ALL
                                SELECT 'custom_instructions' AS block_id, 1000000 AS ord
                                WHERE NULLIF(BTRIM(pc.custom_instructions), '') IS NOT NULL
                                  AND NOT (
                                      jsonb_typeof(pc.block_ids) = 'array'
                                      AND pc.block_ids ? 'custom_instructions'
                                  )
                            ) static_blocks
                        ),
                        '[]'::jsonb
                    ) AS static_ids,
                    COALESCE(
                        (
                            SELECT jsonb_agg(block_id ORDER BY ord)
                            FROM jsonb_array_elements_text(
                                CASE
                                    WHEN jsonb_typeof(pc.block_ids) = 'array' THEN pc.block_ids
                                    ELSE '[]'::jsonb
                                END
                            ) WITH ORDINALITY AS legacy(block_id, ord)
                            WHERE block_id = ANY({dynamic_block_ids})
                        ),
                        '[]'::jsonb
                    ) AS dynamic_ids
                FROM prompt_configs pc
            )
            UPDATE prompt_configs pc
            SET
                static_block_ids = split_legacy.static_ids,
                dynamic_block_ids = split_legacy.dynamic_ids
            FROM split_legacy
            WHERE pc.id = split_legacy.id
            """
        )
    )
    op.drop_column("prompt_configs", "block_ids")


def downgrade() -> None:
    op.add_column(
        "prompt_configs",
        sa.Column(
            "block_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.execute(
        sa.text(
            """
            WITH merged_new AS (
                SELECT
                    pc.id,
                    COALESCE(
                        (
                            SELECT jsonb_agg(block_id ORDER BY first_ord)
                            FROM (
                                SELECT block_id, MIN(ord) AS first_ord
                                FROM (
                                    SELECT block_id, ord
                                    FROM jsonb_array_elements_text(
                                        CASE
                                            WHEN jsonb_typeof(pc.static_block_ids) = 'array'
                                            THEN pc.static_block_ids
                                            ELSE '[]'::jsonb
                                        END
                                    ) WITH ORDINALITY AS static_ids(block_id, ord)
                                    UNION ALL
                                    SELECT block_id, ord + 100000
                                    FROM jsonb_array_elements_text(
                                        CASE
                                            WHEN jsonb_typeof(pc.dynamic_block_ids) = 'array'
                                            THEN pc.dynamic_block_ids
                                            ELSE '[]'::jsonb
                                        END
                                    ) WITH ORDINALITY AS dynamic_ids(block_id, ord)
                                ) combined
                                GROUP BY block_id
                            ) deduped
                        ),
                        '[]'::jsonb
                    ) AS block_ids
                FROM prompt_configs pc
            )
            UPDATE prompt_configs pc
            SET block_ids = merged_new.block_ids
            FROM merged_new
            WHERE pc.id = merged_new.id
            """
        )
    )
    op.drop_column("prompt_configs", "dynamic_block_ids")
    op.drop_column("prompt_configs", "static_block_ids")
