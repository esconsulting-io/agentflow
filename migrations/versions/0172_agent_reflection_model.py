"""Persist the per-agent reflection model.

Revision ID: 0172_agent_reflection_model
Revises: 0171_neutral_agent_prompt_defaults
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0172_agent_reflection_model"
down_revision = "0171_neutral_agent_prompt_defaults"
branch_labels = None
depends_on = None
backward_compatible = True

_DEFAULT_REFLECTION_MODEL = "openai/gpt-5.4-mini"


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "reflection_model",
            sa.String(length=255),
            nullable=False,
            server_default=_DEFAULT_REFLECTION_MODEL,
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "reflection_model")
