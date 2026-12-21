"""Use a provider-neutral platform LLM key-source sentinel.

Revision ID: 0178_neutralize_llm_key_source
Revises: 0177_custom_api_integrations
Create Date: 2026-08-10
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0178_neutralize_llm_key_source"
down_revision = "0177_custom_api_integrations"
branch_labels = None
depends_on = None
backward_compatible = False

_TABLE = "llm_configurations"
_CONSTRAINT = "check_llm_key_source"


def _replace_key_source(*, old: str, new: str) -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.execute(sa.text(f"UPDATE {_TABLE} SET key_source = :new WHERE key_source = :old").bindparams(old=old, new=new))
    op.alter_column(
        _TABLE,
        "key_source",
        existing_type=sa.String(length=50),
        existing_nullable=False,
        server_default=new,
    )
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"key_source IN ('{new}', 'tenant')",
    )


def upgrade() -> None:
    _replace_key_source(old="syncly", new="platform")


def downgrade() -> None:
    _replace_key_source(old="platform", new="syncly")
