"""Make the MCP server auth method authoritative for credential ownership.

Revision ID: 0188_mcp_auth_method_ownership
Revises: 0187_retire_atscale_demo_artifact
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0188_mcp_auth_method_ownership"
down_revision = "0187_retire_atscale_demo_artifact"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "mcp_servers",
        sa.Column("auth_type", sa.String(length=64), nullable=False, server_default="none"),
    )
    op.execute("""
        UPDATE mcp_servers AS server
        SET auth_type = CASE
            WHEN EXISTS (
                  SELECT 1 FROM mcp_credentials AS credential
                  WHERE credential.server_id = server.id AND credential.auth_type = 'oauth'
              ) THEN 'oauth'
            WHEN EXISTS (
                  SELECT 1 FROM mcp_credentials AS credential
                  WHERE credential.server_id = server.id AND credential.auth_type = 'static_headers'
              ) THEN 'static_headers'
            WHEN server.oauth_issuer IS NOT NULL
              OR server.oauth_client_id IS NOT NULL
              OR server.oauth_client_secret_encrypted IS NOT NULL
              OR server.oauth_scopes IS NOT NULL
              OR (
                  server.allowed_credential_scopes = ARRAY['user']::varchar[]
                  AND server.default_credential_scope = 'user'
              )
              THEN 'oauth'
            ELSE 'none'
        END
    """)
    op.execute("""
        UPDATE mcp_servers
        SET allowed_credential_scopes = CASE
                WHEN auth_type = 'oauth' THEN ARRAY['user']::varchar[]
                ELSE ARRAY['tenant']::varchar[]
            END,
            default_credential_scope = CASE WHEN auth_type = 'oauth' THEN 'user' ELSE 'tenant' END
    """)
    op.execute("""
        UPDATE mcp_servers AS server
        SET status = 'disabled'
        WHERE server.auth_type = 'none'
          AND EXISTS (
              SELECT 1 FROM mcp_credentials AS credential
              WHERE credential.server_id = server.id
          )
    """)
    op.execute("""
        UPDATE mcp_credentials AS credential
        SET status = 'disabled', updated_at = NOW()
        FROM mcp_servers AS server
        WHERE credential.server_id = server.id
          AND (
              credential.auth_type <> server.auth_type
              OR (server.auth_type = 'oauth' AND credential.credential_scope <> 'user')
              OR (server.auth_type = 'static_headers' AND credential.credential_scope <> 'tenant')
              OR server.auth_type = 'none'
          )
    """)
    op.execute("""
        UPDATE mcp_credentials AS credential
        SET background_safe = false, updated_at = NOW()
        FROM mcp_servers AS server
        WHERE credential.server_id = server.id
          AND server.auth_type = 'oauth'
    """)
    op.create_check_constraint(
        "check_mcp_servers_auth_type",
        "mcp_servers",
        "auth_type IN ('none', 'static_headers', 'oauth')",
    )
    op.create_check_constraint(
        "check_mcp_servers_auth_scope_ownership",
        "mcp_servers",
        "(auth_type = 'oauth' AND allowed_credential_scopes = ARRAY['user']::varchar[] "
        "AND default_credential_scope = 'user') OR "
        "(auth_type IN ('none', 'static_headers') AND allowed_credential_scopes = ARRAY['tenant']::varchar[] "
        "AND default_credential_scope = 'tenant')",
    )
    # Keep the compatibility default during the rolling application rollout.
    # A later contract migration may remove it after every writer sends auth_type.
    op.add_column(
        "mcp_oauth_states",
        sa.Column("flow_status", sa.String(length=16), nullable=False, server_default="pending"),
    )
    op.add_column("mcp_oauth_states", sa.Column("failure_reason", sa.String(length=64), nullable=True))
    op.create_check_constraint(
        "check_mcp_oauth_states_flow_status",
        "mcp_oauth_states",
        "flow_status IN ('pending', 'completed', 'failed')",
    )
    op.alter_column("mcp_oauth_states", "flow_status", server_default=None)
    op.alter_column("mcp_oauth_states", "state", type_=sa.String(length=255), existing_type=sa.String(length=128))


def downgrade() -> None:
    op.execute("DELETE FROM mcp_oauth_states WHERE length(state) > 128")
    op.alter_column("mcp_oauth_states", "state", type_=sa.String(length=128), existing_type=sa.String(length=255))
    op.drop_constraint("check_mcp_oauth_states_flow_status", "mcp_oauth_states", type_="check")
    op.drop_column("mcp_oauth_states", "failure_reason")
    op.drop_column("mcp_oauth_states", "flow_status")
    op.drop_constraint("check_mcp_servers_auth_scope_ownership", "mcp_servers", type_="check")
    op.drop_constraint("check_mcp_servers_auth_type", "mcp_servers", type_="check")
    op.drop_column("mcp_servers", "auth_type")
