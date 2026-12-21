"""Keep only non-chat restrictions in the retired model deny-list.

Revision ID: 0162_retire_chat_model_deny_list
Revises: 0161_add_agentflow_helper_models
Create Date: 2026-07-25
"""

from alembic import op
import sqlalchemy as sa

revision = "0162_retire_chat_model_deny_list"
down_revision = "0161_add_agentflow_helper_models"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE tenant_config
            SET llm_disabled_models = (
                SELECT COALESCE(jsonb_agg(model ORDER BY ordinality), '[]'::jsonb)
                FROM jsonb_array_elements_text(llm_disabled_models)
                    WITH ORDINALITY AS restriction(model, ordinality)
                WHERE lower(substr(model, strpos(model, '/') + 1)) LIKE '%embedding%'
                   OR lower(substr(model, strpos(model, '/') + 1)) LIKE '%rerank%'
            )
            """
        )
    )


def downgrade() -> None:
    # Chat selections remain in llm_enabled_models; removed deny-list entries cannot be reconstructed.
    pass
