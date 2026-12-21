"""Backfill invalid GPT-5.5 mini model IDs.

Revision ID: 0078_backfill_invalid_gpt55_mini_models
Revises: 0077_conversation_schema_cleanup
Create Date: 2026-05-28
"""

from alembic import op
import sqlalchemy as sa

revision = "0078_backfill_invalid_gpt55_mini_models"
down_revision = "0077_conversation_schema_cleanup"
branch_labels = None
depends_on = None
backward_compatible = False

_INVALID_MODEL = "openai/gpt-5.5-mini"
_REPLACEMENT_MODEL = "openai/gpt-5.4-mini"


def _replace_user_model_setting(path: str) -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE user_settings
            SET settings = jsonb_set(settings, '{{model,{path}}}', CAST(:replacement AS jsonb), false)
            WHERE settings #>> '{{model,{path}}}' = :invalid_model;
            """
        ).bindparams(
            invalid_model=_INVALID_MODEL,
            replacement=f'"{_REPLACEMENT_MODEL}"',
        )
    )


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE agents
            SET
                llm_config = jsonb_set(
                    llm_config::jsonb,
                    '{model}',
                    to_jsonb(CAST(:replacement_model AS text)),
                    false
                )::json,
                updated_at = now()
            WHERE llm_config->>'model' = :invalid_model;
            """
        ).bindparams(
            invalid_model=_INVALID_MODEL,
            replacement_model=_REPLACEMENT_MODEL,
        )
    )
    _replace_user_model_setting("selectedModel")
    _replace_user_model_setting("backgroundModel")
    _replace_user_model_setting("subAgentModel")


def downgrade() -> None:
    # Intentional no-op: the old value was never a valid model ID, and restoring
    # it would reintroduce validation failures when existing agent rows are read.
    pass
