"""Add AgentFlow helper assignments.

Revision ID: 0161_add_agentflow_helper_models
Revises: 0160_curate_openrouter_default_models
Create Date: 2026-07-25
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0161_add_agentflow_helper_models"
down_revision = "0160_curate_openrouter_default_models"
branch_labels = None
depends_on = None
backward_compatible = True

_DEFAULT_HELPER_MODEL = "openai/gpt-5.4-mini"
_DEFAULT_HELPER_MODELS = {
    "autocomplete": _DEFAULT_HELPER_MODEL,
    "conversation_title": _DEFAULT_HELPER_MODEL,
    "follow_up_suggestions": _DEFAULT_HELPER_MODEL,
    "welcome_intro": _DEFAULT_HELPER_MODEL,
}


def upgrade() -> None:
    default = sa.text(f"'{json.dumps(_DEFAULT_HELPER_MODELS)}'::jsonb")
    op.add_column(
        "tenant_config",
        sa.Column("llm_helper_models", postgresql.JSONB(), nullable=False, server_default=default),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "llm_helper_models")
