"""Per-agent reflection criteria, tenant-default judge model, and inheritable
per-agent reflection model.

Revision ID: 0179_reflection_config
Revises: 0178_neutralize_llm_key_source
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0179_reflection_config"
down_revision = "0178_neutralize_llm_key_source"
branch_labels = None
depends_on = None
backward_compatible = False

# The concrete platform default 0172 pinned onto every row. Restored on downgrade
# so the NOT NULL constraint can be re-applied without orphaning inheriting rows.
_LEGACY_REFLECTION_MODEL_DEFAULT = "openai/gpt-5.4-mini"


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("reflection_criteria", sa.Text(), nullable=True),
    )
    op.add_column(
        "tenant_config",
        sa.Column("default_reflection_model", sa.String(length=255), nullable=True),
    )
    # Make the per-agent judge model inheritable: NULL now means "inherit the
    # tenant/global default" instead of pinning a concrete model on every row.
    op.alter_column(
        "agents",
        "reflection_model",
        existing_type=sa.String(length=255),
        nullable=True,
        server_default=None,
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE agents SET reflection_model = '{_LEGACY_REFLECTION_MODEL_DEFAULT}' WHERE reflection_model IS NULL"
    )
    op.alter_column(
        "agents",
        "reflection_model",
        existing_type=sa.String(length=255),
        nullable=False,
        server_default=_LEGACY_REFLECTION_MODEL_DEFAULT,
    )
    op.drop_column("tenant_config", "default_reflection_model")
    op.drop_column("agents", "reflection_criteria")
