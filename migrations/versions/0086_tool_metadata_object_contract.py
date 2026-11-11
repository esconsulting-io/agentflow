"""Normalize tool metadata to JSON object bags.

Revision ID: 0086_tool_metadata_object_contract
Revises: 0085_tenant_llm_model_availability
Create Date: 2026-06-06
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0086_tool_metadata_object_contract"
down_revision = "0085_tenant_llm_model_availability"
branch_labels = None
depends_on = None
backward_compatible = False

_JSONB_OBJECT_DEFAULT = sa.text("'{}'::jsonb")
_TOOLS_EXTRA_METADATA_OBJECT_CHECK = "check_tools_extra_metadata_object"


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE tools
            SET extra_metadata = '{}'::jsonb
            WHERE extra_metadata IS NULL
               OR jsonb_typeof(extra_metadata) <> 'object'
            """
        )
    )
    op.alter_column(
        "tools",
        "extra_metadata",
        existing_type=postgresql.JSONB(),
        nullable=False,
        server_default=_JSONB_OBJECT_DEFAULT,
    )
    op.create_check_constraint(
        _TOOLS_EXTRA_METADATA_OBJECT_CHECK,
        "tools",
        "jsonb_typeof(extra_metadata) = 'object'",
    )


def downgrade() -> None:
    op.drop_constraint(_TOOLS_EXTRA_METADATA_OBJECT_CHECK, "tools", type_="check")
    op.alter_column(
        "tools",
        "extra_metadata",
        existing_type=postgresql.JSONB(),
        nullable=True,
        server_default=None,
    )
