"""Allow OpenRouter LLM provider configs.

Revision ID: 0107_openrouter_llm_provider_constraint
Revises: 0106_trace_phase_part_types
Create Date: 2026-06-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0107_openrouter_llm_provider_constraint"
down_revision = "0106_trace_phase_part_types"
branch_labels = None
depends_on = None
backward_compatible = False

_NEW_PROVIDER_CHECK = "provider IN ('openai', 'anthropic', 'google', 'xai', 'bedrock', 'openrouter')"
_OLD_PROVIDER_CHECK = "provider IN ('openai', 'anthropic', 'google', 'xai')"

# Recreating the old constraint would reject any provider outside its allowlist,
# so downgrade must block every row the old constraint cannot represent.
_DOWNGRADE_BLOCKING_ROWS_SQL = sa.text(
    """
    SELECT EXISTS (
        SELECT 1
        FROM llm_configurations
        WHERE provider NOT IN ('openai', 'anthropic', 'google', 'xai')
        LIMIT 1
    )
    """
)


def upgrade() -> None:
    op.execute("ALTER TABLE llm_configurations DROP CONSTRAINT IF EXISTS check_llm_provider")
    op.create_check_constraint("check_llm_provider", "llm_configurations", _NEW_PROVIDER_CHECK)


def downgrade() -> None:
    has_blocking_rows = op.get_bind().execute(_DOWNGRADE_BLOCKING_ROWS_SQL).scalar()
    if has_blocking_rows:
        raise RuntimeError(
            "Cannot downgrade check_llm_provider while llm_configurations contains provider rows outside the old "
            "openai/anthropic/google/xai allowlist."
        )
    op.execute("ALTER TABLE llm_configurations DROP CONSTRAINT IF EXISTS check_llm_provider")
    op.create_check_constraint("check_llm_provider", "llm_configurations", _OLD_PROVIDER_CHECK)
