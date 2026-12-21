"""Use the curated OpenRouter selection for new tenants.

Revision ID: 0160_curate_openrouter_default_models
Revises: 0159_prompt_injection_guardrail
Create Date: 2026-07-25
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0160_curate_openrouter_default_models"
down_revision = "0159_prompt_injection_guardrail"
branch_labels = None
depends_on = None
backward_compatible = False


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
_DEFAULTS = (*_NON_OPENROUTER_DEFAULTS, *_OPENROUTER_DEFAULTS)


def upgrade() -> None:
    op.alter_column(
        "tenant_config",
        "llm_enabled_models",
        existing_type=postgresql.JSONB(),
        server_default=sa.text(f"'{json.dumps(_DEFAULTS)}'::jsonb"),
    )


def downgrade() -> None:
    op.alter_column(
        "tenant_config",
        "llm_enabled_models",
        existing_type=postgresql.JSONB(),
        server_default=sa.text(f"'{json.dumps(_NON_OPENROUTER_DEFAULTS)}'::jsonb"),
    )
