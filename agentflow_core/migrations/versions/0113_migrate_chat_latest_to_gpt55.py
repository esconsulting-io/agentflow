"""Migrate Chat Latest selections to production GPT-5.5.

Revision ID: 0113_migrate_chat_latest_to_gpt55
Revises: 0112_llm_request_snapshots
Create Date: 2026-07-02
"""

from alembic import op
import sqlalchemy as sa

revision = "0113_migrate_chat_latest_to_gpt55"
down_revision = "0112_llm_request_snapshots"
branch_labels = None
depends_on = None
backward_compatible = False

_INVALID_MODEL = "openai/chat-latest"
_REPLACEMENT_MODEL = "openai/gpt-5.5"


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
                -- agents.llm_config is a JSON column, so preserve the schema
                -- type after using jsonb_set to update the nested model key.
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
    op.execute(
        sa.text(
            """
            UPDATE tenant_config
            SET llm_disabled_models = (
                SELECT COALESCE(jsonb_agg(item.value ORDER BY item.ordinality), '[]'::jsonb)
                FROM jsonb_array_elements(llm_disabled_models) WITH ORDINALITY AS item(value, ordinality)
                WHERE item.value <> to_jsonb(CAST(:invalid_model AS text))
            )
            WHERE llm_disabled_models ? :invalid_model;
            """
        ).bindparams(invalid_model=_INVALID_MODEL)
    )
    op.execute(
        sa.text(
            """
            UPDATE llm_configurations
            SET allowed_models = (
                SELECT COALESCE(jsonb_agg(item.value ORDER BY item.ordinality), '[]'::jsonb)
                FROM jsonb_array_elements(allowed_models) WITH ORDINALITY AS item(value, ordinality)
                WHERE item.value <> to_jsonb(CAST(:invalid_model AS text))
            )
            WHERE allowed_models ? :invalid_model;
            """
        ).bindparams(invalid_model=_INVALID_MODEL)
    )


def downgrade() -> None:
    # Intentional no-op: chat-latest is a specialized moving ChatGPT alias that
    # OpenAI does not recommend for production API usage, and platform projects
    # without that entitlement receive model_not_found.
    pass
