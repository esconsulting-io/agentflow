"""Add tenant-defined API integration definitions.

Revision ID: 0177_custom_api_integrations
Revises: 0176_merge_email_html_guardrail_head
Create Date: 2026-08-05
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0177_custom_api_integrations"
down_revision = "0176_merge_email_html_guardrail_head"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "custom_api_integrations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("slug", sa.String(length=63), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.String(length=32), nullable=False),
        sa.Column("auth_header_name", sa.String(length=128), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("updated_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("slug = btrim(slug) AND slug ~ '^[a-z][a-z0-9_]*$'", name="check_custom_api_slug"),
        sa.CheckConstraint("btrim(display_name) <> ''", name="check_custom_api_display_name"),
        sa.CheckConstraint("btrim(description) <> ''", name="check_custom_api_description"),
        sa.CheckConstraint("btrim(base_url) <> ''", name="check_custom_api_base_url"),
        sa.CheckConstraint("auth_type IN ('api_key', 'none')", name="check_custom_api_auth_type"),
        sa.CheckConstraint(
            "(auth_type = 'none' AND auth_header_name IS NULL) OR "
            "(auth_type = 'api_key' AND auth_header_name IS NOT NULL AND btrim(auth_header_name) <> '')",
            name="check_custom_api_auth_header",
        ),
        sa.CheckConstraint("revision >= 1", name="check_custom_api_revision"),
    )
    op.create_index(
        "uq_custom_api_integrations_active_slug",
        "custom_api_integrations",
        ["slug"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index("ix_custom_api_integrations_active", "custom_api_integrations", ["is_active"])


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            DELETE FROM agent_tools
            WHERE tool_id IN (
                SELECT id FROM tools
                WHERE extra_metadata->>'created_via' = 'custom_api_integration'
            )
            """
        )
    )
    bind.execute(sa.text("DELETE FROM tools WHERE extra_metadata->>'created_via' = 'custom_api_integration'"))
    bind.execute(sa.text("DELETE FROM tenant_integrations WHERE integration_id LIKE 'custom_api:%'"))
    op.drop_index("ix_custom_api_integrations_active", table_name="custom_api_integrations")
    op.drop_index("uq_custom_api_integrations_active_slug", table_name="custom_api_integrations")
    op.drop_table("custom_api_integrations")
