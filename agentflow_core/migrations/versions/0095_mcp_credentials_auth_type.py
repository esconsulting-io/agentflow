"""Rename MCP credential auth strategy to auth type.

Revision ID: 0095_mcp_credentials_auth_type
Revises: 0094_skill_ownership_and_bigint_part_seq
Create Date: 2026-06-11
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0095_mcp_credentials_auth_type"
down_revision = "0094_skill_ownership_and_bigint_part_seq"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.alter_column(
        "mcp_credentials",
        "auth_strategy",
        new_column_name="auth_type",
        existing_type=sa.String(length=64),
        existing_nullable=False,
    )
    op.execute(
        "ALTER TABLE mcp_credentials "
        "RENAME CONSTRAINT check_mcp_credentials_auth_strategy TO check_mcp_credentials_auth_type"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE mcp_credentials "
        "RENAME CONSTRAINT check_mcp_credentials_auth_type TO check_mcp_credentials_auth_strategy"
    )
    op.alter_column(
        "mcp_credentials",
        "auth_type",
        new_column_name="auth_strategy",
        existing_type=sa.String(length=64),
        existing_nullable=False,
    )
