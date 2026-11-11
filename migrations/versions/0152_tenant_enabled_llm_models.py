"""Add explicit chat-model selection and require persisted BYO allowlists.

Revision ID: 0152_tenant_enabled_llm_models
Revises: 0151_remove_retired_user_settings
Create Date: 2026-07-20
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0152_tenant_enabled_llm_models"
down_revision = "0151_remove_retired_user_settings"
branch_labels = None
depends_on = None
backward_compatible = False


# Immutable cutover snapshot. These are the AgentFlow chat models that were
# available before selection became explicit. Provider-discovered models are
# deliberately absent, so discovery never grants tenant access by itself.
_CUTOVER_ENABLED_MODELS = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano",
    "anthropic/claude-sonnet-4-20250514",
    "anthropic/claude-opus-4-20250522",
    "anthropic/claude-opus-4-1-20250805",
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
    "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
    "xai/grok-3",
    "xai/grok-3-mini",
    "xai/grok-4",
    "xai/grok-4.3",
    "xai/grok-4.20",
    "xai/grok-4.20-0309-reasoning",
    "xai/grok-4.20-non-reasoning",
    "xai/grok-4.20-0309-non-reasoning",
    "xai/grok-4.20-multi-agent",
    "xai/grok-4.20-multi-agent-0309",
    "xai/grok-4-1-fast-reasoning",
    "xai/grok-4-1-fast-non-reasoning",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.5-flash",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-pro",
    "gemini/gemini-2.5-flash",
    "gemini/gemini-2.5-flash-lite",
    "openrouter/openai/gpt-5.4",
    "openrouter/openai/gpt-5.4-mini",
    "openrouter/openai/gpt-5.4-nano",
    "openrouter/anthropic/claude-opus-4.8",
    "openrouter/anthropic/claude-sonnet-4.6",
    "openrouter/anthropic/claude-haiku-4.5",
    "openrouter/google/gemini-3.1-pro-preview",
    "openrouter/google/gemini-3.5-flash",
    "openrouter/x-ai/grok-4.3",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/openai/gpt-oss-safeguard-20b",
)


def _cutover_models_json() -> str:
    return json.dumps(_CUTOVER_ENABLED_MODELS)


def _cutover_models_server_default() -> sa.TextClause:
    return sa.text(f"'{_cutover_models_json()}'::jsonb")


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column(
            "llm_enabled_models",
            postgresql.JSONB(),
            nullable=False,
            server_default=_cutover_models_server_default(),
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE tenant_config
            SET llm_enabled_models = (
                SELECT COALESCE(jsonb_agg(candidate.model ORDER BY candidate.ordinality), '[]'::jsonb)
                FROM jsonb_array_elements_text(CAST(:cutover_models AS jsonb))
                    WITH ORDINALITY AS candidate(model, ordinality)
                WHERE NOT (tenant_config.llm_disabled_models ? candidate.model)
            )
            """
        ).bindparams(cutover_models=_cutover_models_json())
    )
    op.execute(
        sa.text(
            """
            UPDATE llm_configurations
            SET allowed_models = '[]'::jsonb
            WHERE allowed_models IS NULL
            """
        )
    )
    op.alter_column(
        "llm_configurations",
        "allowed_models",
        existing_type=postgresql.JSONB(),
        nullable=False,
        server_default=sa.text("'[]'::jsonb"),
    )


def downgrade() -> None:
    op.alter_column(
        "llm_configurations",
        "allowed_models",
        existing_type=postgresql.JSONB(),
        nullable=True,
        server_default=None,
    )
    op.execute(
        sa.text(
            """
            UPDATE tenant_config
            SET llm_disabled_models = (
                SELECT COALESCE(
                    jsonb_agg(restriction.model ORDER BY restriction.source, restriction.ordinality),
                    '[]'::jsonb
                )
                FROM (
                    SELECT disabled.model, 0 AS source, disabled.ordinality
                    FROM jsonb_array_elements_text(tenant_config.llm_disabled_models)
                        WITH ORDINALITY AS disabled(model, ordinality)
                    WHERE NOT (CAST(:cutover_models AS jsonb) ? disabled.model)

                    UNION ALL

                    SELECT candidate.model, 1 AS source, candidate.ordinality
                    FROM jsonb_array_elements_text(CAST(:cutover_models AS jsonb))
                        WITH ORDINALITY AS candidate(model, ordinality)
                    WHERE NOT (tenant_config.llm_enabled_models ? candidate.model)
                ) AS restriction
            )
            """
        ).bindparams(cutover_models=_cutover_models_json())
    )
    op.drop_column("tenant_config", "llm_enabled_models")
