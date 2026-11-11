"""Stop provisioning OpenRouter's delisted Nemotron 3 Nano free route.

OpenRouter no longer lists ``nvidia/nemotron-3-nano-30b-a3b:free`` (catalog fixture captured 2026-09-27), so the
code catalog dropped the route. New tenants must not start with a model that cannot be dispatched, and existing
tenant selections must not keep advertising it.

Revision ID: 0276_drop_delisted_openrouter_nemotron
Revises: 0275_conversation_scoped_execution_part_ids
Create Date: 2026-09-27
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0276_drop_delisted_openrouter_nemotron"
down_revision = "0275_conversation_scoped_execution_part_ids"
branch_labels = None
depends_on = None
backward_compatible = False

_DELISTED_MODEL_ID = "openrouter/nvidia/nemotron-3-nano-30b-a3b:free"
_NON_OPENROUTER_DEFAULTS = (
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
)
_OPENROUTER_DEFAULTS = (
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/nvidia/nemotron-3-nano-30b-a3b:free",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
)
_PREVIOUS_DEFAULTS = (*_NON_OPENROUTER_DEFAULTS, *_OPENROUTER_DEFAULTS)
_DEFAULTS = tuple(model_id for model_id in _PREVIOUS_DEFAULTS if model_id != _DELISTED_MODEL_ID)


def _set_enabled_models_default(model_ids: tuple[str, ...]) -> None:
    op.alter_column(
        "tenant_config",
        "llm_enabled_models",
        existing_type=postgresql.JSONB(),
        server_default=sa.text(f"'{json.dumps(model_ids)}'::jsonb"),
    )


def upgrade() -> None:
    _set_enabled_models_default(_DEFAULTS)
    op.execute(
        sa.text("UPDATE tenant_config SET llm_enabled_models = llm_enabled_models - :model_id").bindparams(
            model_id=_DELISTED_MODEL_ID
        )
    )


def downgrade() -> None:
    # Removed tenant selections cannot be reconstructed; the delisted route is not dispatchable anyway.
    _set_enabled_models_default(_PREVIOUS_DEFAULTS)
