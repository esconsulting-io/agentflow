"""Add MCP server and credential tables.

Revision ID: 0086_mcp_servers
Revises: 0085_tenant_llm_model_availability
Create Date: 2026-06-06
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0086_mcp_servers"
down_revision = "0085_tenant_llm_model_availability"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "mcp_servers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("endpoint_url", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="active", nullable=False),
        sa.Column("allowed_credential_scopes", postgresql.ARRAY(sa.String(length=16)), nullable=False),
        sa.Column("default_credential_scope", sa.String(length=16), nullable=False),
        sa.Column("tenant_context_header", sa.String(length=255), nullable=True),
        sa.Column("last_catalog", postgresql.JSONB(), nullable=True),
        sa.Column("catalog_digest", sa.String(length=64), nullable=True),
        sa.Column("last_discovered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="check_mcp_servers_status"),
        sa.CheckConstraint(
            "cardinality(allowed_credential_scopes) > 0 "
            "AND allowed_credential_scopes <@ ARRAY['tenant', 'user']::varchar[]",
            name="check_mcp_servers_allowed_credential_scopes",
        ),
        sa.CheckConstraint(
            "default_credential_scope = ANY(allowed_credential_scopes)",
            name="check_mcp_servers_default_scope_allowed",
        ),
    )
    op.create_index("idx_mcp_servers_name", "mcp_servers", ["name"], unique=True)
    op.create_index("idx_mcp_servers_status", "mcp_servers", ["status"])

    op.create_table(
        "mcp_credentials",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("credential_scope", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("auth_strategy", sa.String(length=64), nullable=False),
        sa.Column("encrypted_payload", postgresql.JSONB(), nullable=True),
        sa.Column("status", sa.String(length=32), server_default="active", nullable=False),
        sa.Column("background_safe", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("refreshable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("credential_scope IN ('tenant', 'user')", name="check_mcp_credentials_scope"),
        sa.CheckConstraint(
            "(credential_scope = 'tenant' AND user_id IS NULL) OR "
            "(credential_scope = 'user' AND user_id IS NOT NULL AND user_id = btrim(user_id) AND user_id <> '')",
            name="check_mcp_credentials_user_scope",
        ),
        sa.CheckConstraint(
            "auth_strategy IN ('none', 'static_headers')",
            name="check_mcp_credentials_auth_strategy",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')",
            name="check_mcp_credentials_status",
        ),
    )
    op.create_index("idx_mcp_credentials_server", "mcp_credentials", ["server_id"])
    op.create_index("idx_mcp_credentials_user", "mcp_credentials", ["user_id"])
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_mcp_credentials_server_scope_user
        ON mcp_credentials (server_id, credential_scope, COALESCE(user_id, ''))
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_mcp_credentials_server_scope_user")
    op.drop_index("idx_mcp_credentials_user", table_name="mcp_credentials")
    op.drop_index("idx_mcp_credentials_server", table_name="mcp_credentials")
    op.drop_table("mcp_credentials")
    op.drop_index("idx_mcp_servers_status", table_name="mcp_servers")
    op.drop_index("idx_mcp_servers_name", table_name="mcp_servers")
    op.drop_table("mcp_servers")
