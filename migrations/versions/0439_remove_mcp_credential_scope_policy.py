"""Derive MCP credential ownership solely from auth_type.

Revision ID: 0439_remove_mcp_credential_scope_policy
Revises: 0438_mcp_registered_clients
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0439_remove_mcp_credential_scope_policy"
down_revision = "0438_mcp_registered_clients"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "mcp_servers", sa.Column("trust_read_only_hints", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.execute(
        sa.text("""
        UPDATE tools SET configuration = jsonb_set(
            configuration, '{mcp}', (configuration->'mcp') - 'credential_scope_policy'
        )
        WHERE source = 'mcp_server' AND jsonb_typeof(configuration->'mcp') = 'object'
          AND configuration->'mcp' ? 'credential_scope_policy'
    """)
    )
    op.drop_constraint("check_mcp_servers_auth_scope_ownership", "mcp_servers", type_="check")
    op.drop_constraint("check_mcp_servers_allowed_credential_scopes", "mcp_servers", type_="check")
    op.drop_constraint("check_mcp_servers_default_scope_allowed", "mcp_servers", type_="check")
    op.drop_column("mcp_servers", "allowed_credential_scopes")
    op.drop_column("mcp_servers", "default_credential_scope")


def downgrade() -> None:
    op.drop_column("mcp_servers", "trust_read_only_hints")
    op.add_column("mcp_servers", sa.Column("allowed_credential_scopes", postgresql.ARRAY(sa.String(16))))
    op.add_column("mcp_servers", sa.Column("default_credential_scope", sa.String(16)))
    op.execute(
        sa.text("""
        UPDATE mcp_servers SET
            allowed_credential_scopes = CASE WHEN auth_type = 'oauth' THEN ARRAY['user']::varchar[]
                ELSE ARRAY['tenant']::varchar[] END,
            default_credential_scope = CASE WHEN auth_type = 'oauth' THEN 'user' ELSE 'tenant' END
    """)
    )
    op.alter_column("mcp_servers", "allowed_credential_scopes", nullable=False)
    op.alter_column("mcp_servers", "default_credential_scope", nullable=False)
    op.create_check_constraint(
        "check_mcp_servers_auth_scope_ownership",
        "mcp_servers",
        """
        (auth_type = 'oauth' AND allowed_credential_scopes = ARRAY['user']::varchar[]
            AND default_credential_scope = 'user') OR
        (auth_type IN ('none', 'static_headers') AND allowed_credential_scopes = ARRAY['tenant']::varchar[]
            AND default_credential_scope = 'tenant')
    """,
    )
    op.create_check_constraint(
        "check_mcp_servers_allowed_credential_scopes",
        "mcp_servers",
        """
        cardinality(allowed_credential_scopes) > 0
        AND allowed_credential_scopes <@ ARRAY['tenant', 'user']::varchar[]
    """,
    )
    op.create_check_constraint(
        "check_mcp_servers_default_scope_allowed",
        "mcp_servers",
        "default_credential_scope = ANY(allowed_credential_scopes)",
    )
    op.execute(
        sa.text("""
        UPDATE tools t SET configuration = jsonb_set(configuration, '{mcp,credential_scope_policy}',
            to_jsonb(CASE WHEN s.auth_type = 'oauth' THEN 'user_required' ELSE 'tenant_required' END::text))
        FROM mcp_servers s WHERE t.source = 'mcp_server'
            AND jsonb_typeof(t.configuration->'mcp') = 'object'
            AND t.configuration->'mcp'->>'server_id' = s.id::text
    """)
    )
