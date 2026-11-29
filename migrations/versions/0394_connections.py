"""Add account connections and their OAuth authorization flows.

Only creates two new tables. No existing table is altered or locked.

Revision ID: 0394_connections
Revises: 0393_client_producer_recovery
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0394_connections"
down_revision = "0393_client_producer_recovery"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "connections",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("provider_id", sa.String(128), nullable=False),
        sa.Column("auth_method", sa.String(32), nullable=False),
        sa.Column("owner_kind", sa.String(16), nullable=False),
        sa.Column("owner_user_id", sa.String(255), nullable=True),
        sa.Column("external_account_id", sa.String(255), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("granted_capabilities", postgresql.JSONB(), nullable=False),
        sa.Column("granted_scopes", postgresql.JSONB(), nullable=False),
        sa.Column("shared_with", postgresql.JSONB(), nullable=True),
        sa.Column("secret_ciphertext", sa.Text(), nullable=False),
        sa.Column("key_id", sa.String(64), nullable=False),
        sa.Column("secret_version", sa.Integer(), nullable=False),
        sa.Column("offline", sa.Boolean(), nullable=False),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("issuer", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "auth_method IN ('oauth2_authorization_code', 'api_key', 'personal_access_token')",
            name="check_connections_auth_method",
        ),
        sa.CheckConstraint(
            "(owner_kind = 'user' AND owner_user_id IS NOT NULL AND owner_user_id = btrim(owner_user_id) "
            "AND owner_user_id <> '' AND shared_with IS NULL) OR "
            "(owner_kind = 'workspace' AND owner_user_id IS NULL AND jsonb_typeof(shared_with) = 'array')",
            name="check_connections_owner",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'needs_reauth', 'revoked', 'disabled')",
            name="check_connections_status",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(granted_capabilities) = 'array' AND jsonb_typeof(granted_scopes) = 'array'",
            name="check_connections_grants_arrays",
        ),
        sa.CheckConstraint("secret_version > 0", name="check_connections_secret_version"),
        sa.CheckConstraint(
            "external_account_id <> '' AND label <> '' AND provider_id <> ''",
            name="check_connections_identity_text",
        ),
    )
    op.create_index(
        "uq_connections_user_account",
        "connections",
        ["owner_user_id", "provider_id", "external_account_id"],
        unique=True,
        postgresql_where=sa.text("owner_kind = 'user'"),
    )
    op.create_index(
        "uq_connections_workspace_account",
        "connections",
        ["provider_id", "external_account_id"],
        unique=True,
        postgresql_where=sa.text("owner_kind = 'workspace'"),
    )
    op.create_index(
        "uq_connections_user_default",
        "connections",
        ["owner_user_id", "provider_id"],
        unique=True,
        postgresql_where=sa.text("owner_kind = 'user' AND is_default"),
    )
    op.create_index(
        "uq_connections_workspace_default",
        "connections",
        ["provider_id"],
        unique=True,
        postgresql_where=sa.text("owner_kind = 'workspace' AND is_default"),
    )
    op.create_table(
        "connection_oauth_states",
        sa.Column("state", sa.String(255), primary_key=True),
        sa.Column("provider_id", sa.String(128), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("requested_capabilities", postgresql.JSONB(), nullable=False),
        sa.Column("requested_scopes", postgresql.JSONB(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("completion_url", sa.Text(), nullable=False),
        sa.Column("verifier_ciphertext", sa.Text(), nullable=False),
        sa.Column("key_id", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "user_id = btrim(user_id) AND user_id <> ''",
            name="check_connection_oauth_states_user",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(requested_capabilities) = 'array' AND jsonb_typeof(requested_scopes) = 'array'",
            name="check_connection_oauth_states_arrays",
        ),
    )
    op.create_index("idx_connection_oauth_states_expires_at", "connection_oauth_states", ["expires_at"])


def downgrade() -> None:
    op.drop_index("idx_connection_oauth_states_expires_at", table_name="connection_oauth_states")
    op.drop_table("connection_oauth_states")
    op.drop_index("uq_connections_workspace_default", table_name="connections")
    op.drop_index("uq_connections_user_default", table_name="connections")
    op.drop_index("uq_connections_workspace_account", table_name="connections")
    op.drop_index("uq_connections_user_account", table_name="connections")
    op.drop_table("connections")
