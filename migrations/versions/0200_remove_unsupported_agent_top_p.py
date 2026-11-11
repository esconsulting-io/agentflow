"""Remove persisted Top P values unsupported by the model capability contract.

Revision ID: 0200_remove_unsupported_agent_top_p
Revises: 0199_retire_budget_capture_fence
Create Date: 2026-08-20
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0200_remove_unsupported_agent_top_p"
down_revision = "0199_retire_budget_capture_fence"
branch_labels = None
depends_on = None
backward_compatible = False

_UNSUPPORTED_TOP_P_MODELS = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "openrouter/anthropic/claude-opus-4.8",
)
_DEFAULT_LLM_CONFIG = (
    '{"model": "openai/gpt-5.4", "temperature": 1.0, "max_tokens": 16384, '
    '"frequency_penalty": 0.0, "presence_penalty": 0.0}'
)


def upgrade() -> None:
    """Repair invalid persisted configs before strict runtime hydration resumes."""
    op.execute(
        sa.text(
            """
            UPDATE agents
            SET
                llm_config = (llm_config::jsonb - 'top_p')::json,
                updated_at = now()
            WHERE llm_config::jsonb ? 'top_p'
              AND llm_config->>'model' = ANY(:unsupported_models);
            """
        ).bindparams(unsupported_models=list(_UNSUPPORTED_TOP_P_MODELS))
    )
    op.alter_column(
        "agents",
        "llm_config",
        existing_type=sa.JSON(),
        existing_nullable=False,
        server_default=sa.text(f"'{_DEFAULT_LLM_CONFIG}'::json"),
    )


def downgrade() -> None:
    # Intentional no-op: restoring Top P would reintroduce configurations that
    # the provider contract rejects during agent hydration and request setup.
    pass
