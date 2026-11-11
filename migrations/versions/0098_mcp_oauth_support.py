"""Add MCP OAuth foundation: auth type, server oauth config, oauth state table.

Revision ID: 0098_mcp_oauth_support
Revises: 0097_admin_audit_skill_revisions
Create Date: 2026-06-12
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0098_mcp_oauth_support"
down_revision = "0097_admin_audit_skill_revisions"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # mcp_credentials: broaden auth_type + status, add token_expires_at.
    op.drop_constraint("check_mcp_credentials_auth_type", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_auth_type",
        "mcp_credentials",
        "auth_type IN ('none', 'static_headers', 'oauth')",
    )
    op.drop_constraint("check_mcp_credentials_status", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_status",
        "mcp_credentials",
        "status IN ('active', 'disabled', 'needs_reauth')",
    )
    op.add_column("mcp_credentials", sa.Column("token_expires_at", sa.DateTime(), nullable=True))

    # mcp_servers: optional OAuth client configuration.
    op.add_column("mcp_servers", sa.Column("oauth_issuer", sa.Text(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_client_id", sa.Text(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_client_secret_encrypted", sa.Text(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_scopes", sa.Text(), nullable=True))

    # mcp_oauth_states: short-lived authorization-flow state, mirrors credential scope pairing.
    op.create_table(
        "mcp_oauth_states",
        sa.Column("state", sa.String(length=128), primary_key=True),
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("credential_scope", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("encrypted_payload", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "credential_scope IN ('tenant', 'user')",
            name="check_mcp_oauth_states_scope",
        ),
        sa.CheckConstraint(
            "(credential_scope = 'tenant' AND user_id IS NULL) OR "
            "(credential_scope = 'user' AND user_id IS NOT NULL AND user_id = btrim(user_id) AND user_id <> '')",
            name="check_mcp_oauth_states_user_scope",
        ),
    )
    op.create_index("idx_mcp_oauth_states_expires_at", "mcp_oauth_states", ["expires_at"])


def downgrade() -> None:
    op.drop_index("idx_mcp_oauth_states_expires_at", table_name="mcp_oauth_states")
    op.drop_table("mcp_oauth_states")

    op.drop_column("mcp_servers", "oauth_scopes")
    op.drop_column("mcp_servers", "oauth_client_secret_encrypted")
    op.drop_column("mcp_servers", "oauth_client_id")
    op.drop_column("mcp_servers", "oauth_issuer")

    op.drop_column("mcp_credentials", "token_expires_at")
    op.drop_constraint("check_mcp_credentials_status", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_status",
        "mcp_credentials",
        "status IN ('active', 'disabled')",
    )
    op.drop_constraint("check_mcp_credentials_auth_type", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_auth_type",
        "mcp_credentials",
        "auth_type IN ('none', 'static_headers')",
    )
