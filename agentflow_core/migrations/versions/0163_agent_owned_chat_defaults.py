"""Move memory policy and generation defaults to agents.

Revision ID: 0163_agent_owned_chat_defaults
Revises: 0162_retire_chat_model_deny_list
Create Date: 2026-07-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0163_agent_owned_chat_defaults"
down_revision = "0162_retire_chat_model_deny_list"
branch_labels = None
depends_on = None
backward_compatible = False

_DEFAULT_MEMORY_POLICY = (
    '{"archival_auto_recall": false, "conversation_auto_recall": false, '
    '"min_score": 0.25, "archival_limit": 10, "conversation_limit": 1, '
    '"conversation_max_chars": 3000, "include_user_core": true, "include_agent_core": true}'
)
_DEFAULT_LLM_CONFIG = (
    '{"model": "openai/gpt-5.4", "temperature": 1.0, "max_tokens": 16384, '
    '"top_p": 1.0, "frequency_penalty": 0.0, "presence_penalty": 0.0}'
)


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "memory_policy",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text(f"'{_DEFAULT_MEMORY_POLICY}'::jsonb"),
        ),
    )
    op.execute(
        f"""UPDATE agents
        SET llm_config = (
            '{_DEFAULT_LLM_CONFIG}'::jsonb
            || COALESCE(llm_config, '{{}}'::json)::jsonb
        )::json"""
    )
    op.alter_column(
        "agents",
        "llm_config",
        existing_type=sa.JSON(),
        nullable=False,
        server_default=sa.text(f"'{_DEFAULT_LLM_CONFIG}'::json"),
    )
    op.execute(
        """
        UPDATE user_settings
        SET settings = (settings - 'generation'::text)
            #- ARRAY['general', 'reasoningEffort']::text[]
            #- ARRAY['general', 'reasoningSummary']::text[]
            #- ARRAY['capabilities', 'enableReflection']::text[]
            #- ARRAY['capabilities', 'archivalAutoRecall']::text[]
            #- ARRAY['capabilities', 'conversationAutoRecall']::text[]
            #- ARRAY['model', 'selectedModel']::text[]
            #- ARRAY['model', 'pinnedDefaultModel']::text[]
            #- ARRAY['model', 'backgroundModel']::text[]
            #- ARRAY['model', 'subAgentModel']::text[]
            #- ARRAY['model', 'subAgentReasoningEffort']::text[]
        WHERE settings ? 'generation'
           OR (settings #> '{general}') ?| ARRAY['reasoningEffort', 'reasoningSummary']
           OR (settings #> '{capabilities}') ?| ARRAY[
               'enableReflection',
               'archivalAutoRecall',
               'conversationAutoRecall'
           ]
           OR (settings #> '{model}') ?| ARRAY[
               'selectedModel',
               'pinnedDefaultModel',
               'backgroundModel',
               'subAgentModel',
               'subAgentReasoningEffort'
           ]
        """
    )


def downgrade() -> None:
    op.alter_column(
        "agents",
        "llm_config",
        existing_type=sa.JSON(),
        nullable=True,
        server_default=None,
    )
    op.drop_column("agents", "memory_policy")
    # Removed user defaults cannot be reconstructed without inventing values.
