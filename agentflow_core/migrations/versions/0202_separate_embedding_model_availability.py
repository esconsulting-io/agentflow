"""Separate embedding availability from tenant LLM model access.

Revision ID: 0202_separate_embedding_model_availability
Revises: 0201_merge_agent_top_p_and_lab_session_heads
Create Date: 2026-08-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0202_separate_embedding_model_availability"
down_revision = "0201_merge_agent_top_p_and_lab_session_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column(
            "llm_enabled_embedding_models",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[\"openai/text-embedding-3-small\"]'::jsonb"),
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE tenant_config
            SET llm_enabled_embedding_models = COALESCE(
                (
                    SELECT jsonb_build_array(MIN(candidate.model))
                    FROM (
                        SELECT DISTINCT model
                        FROM llm_configurations
                        CROSS JOIN LATERAL jsonb_array_elements_text(
                            llm_configurations.allowed_models
                        ) AS candidate(model)
                        WHERE model IN (
                            'openai/text-embedding-3-small',
                            'openai/text-embedding-3-large',
                            'openai/text-embedding-ada-002'
                        )
                        AND llm_configurations.is_active IS TRUE
                        AND llm_configurations.deleted_at IS NULL
                    ) AS candidate
                    HAVING COUNT(*) = 1
                ),
                '[\"openai/text-embedding-3-small\"]'::jsonb
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE llm_configurations
            SET allowed_models = (
                SELECT COALESCE(jsonb_agg(model ORDER BY ordinality), '[]'::jsonb)
                FROM jsonb_array_elements_text(allowed_models)
                    WITH ORDINALITY AS candidate(model, ordinality)
                WHERE lower(substr(model, strpos(model, '/') + 1)) NOT LIKE '%embedding%'
            )
            WHERE allowed_models IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    raise RuntimeError(
        "0202_separate_embedding_model_availability cannot be downgraded without restoring removed embedding allowlists"
    )
