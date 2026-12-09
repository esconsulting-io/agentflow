"""Merge the four OAuth flow-state tables into one ``oauth_flow_states`` table (CQ-094).

``slack_oauth_states``, ``slack_user_link_oauth_states``, ``mcp_oauth_states`` and ``connection_oauth_states`` each
held short-lived, single-use authorization flows with their own key, clock type and expiry sweep. They become one
table keyed by the SHA-256 of the state (the raw state is no longer stored), with ``flow_kind`` naming the
integration, typed subject columns (the Slack user-link ``tenant_id`` moves into ``payload`` as provenance, rulebook
DATA-4), a ``payload`` object for the kind's remaining fields (secrets stay the
ciphertext each integration already wrote) and ``timestamptz`` clocks.

Upgrade copies every row, so a flow a user started before the deploy still completes after it. Downgrade recreates
the four tables and copies Slack user-link flows back (that table was already keyed by the hash). The other three
were keyed by the raw state, which the hash cannot give back, so their in-flight flows (at most a few minutes old)
are dropped on downgrade and the user starts the connection again.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0478_oauth_flow_states"
down_revision = "0466_conversation_reference_fks"
branch_labels = None
depends_on = None
backward_compatible = False

_HASH = "encode(sha256(convert_to({column}, 'UTF8')), 'hex')"


def upgrade() -> None:
    op.create_table(
        "oauth_flow_states",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("flow_kind", sa.String(32), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=True),
        sa.Column(
            "bot_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("slack_bots.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("provider_id", sa.String(128), nullable=True),
        sa.Column("credential_grant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("redirect_uri", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("flow_status", sa.String(16), nullable=False, server_default=sa.text("'pending'::character varying")),
        sa.Column("failure_reason", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("state_hash ~ '^[0-9a-f]{64}$'", name="ck_oauth_flow_states_state_hash"),
        sa.CheckConstraint(
            "flow_kind IN ('slack_install', 'slack_user_link', 'mcp_server', 'connection')",
            name="ck_oauth_flow_states_flow_kind",
        ),
        sa.CheckConstraint(
            "flow_status IN ('pending', 'completed', 'failed')", name="ck_oauth_flow_states_flow_status"
        ),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_oauth_flow_states_payload"),
        sa.CheckConstraint(
            "user_id IS NULL OR (user_id = btrim(user_id) AND user_id <> '')", name="ck_oauth_flow_states_user"
        ),
        sa.CheckConstraint(
            "(flow_kind = 'slack_install' AND bot_id IS NOT NULL AND user_id IS NOT NULL) "
            "OR (flow_kind = 'slack_user_link' AND bot_id IS NOT NULL AND payload ? 'tenant_id' "
            "AND user_id LIKE 'afp:v1:human:%' AND redirect_uri IS NOT NULL) "
            "OR (flow_kind = 'mcp_server' AND server_id IS NOT NULL AND redirect_uri IS NOT NULL) "
            "OR (flow_kind = 'connection' AND provider_id IS NOT NULL AND user_id IS NOT NULL "
            "AND redirect_uri IS NOT NULL)",
            name="ck_oauth_flow_states_subject",
        ),
        sa.CheckConstraint(
            "credential_grant_id IS NULL OR flow_kind = 'mcp_server'", name="ck_oauth_flow_states_grant"
        ),
    )
    op.create_index("idx_oauth_flow_states_expires_at", "oauth_flow_states", ["expires_at"])
    op.create_index(
        "idx_oauth_flow_states_mcp_server",
        "oauth_flow_states",
        ["server_id", "user_id"],
        postgresql_where=sa.text("flow_kind = 'mcp_server'"),
    )

    op.execute(f"""
        INSERT INTO oauth_flow_states
            (state_hash, flow_kind, user_id, bot_id, redirect_uri, expires_at, consumed_at, created_at)
        SELECT {_HASH.format(column="state")}, 'slack_install', admin_user_id, bot_id, redirect_uri,
               expires_at, consumed_at, created_at
        FROM slack_oauth_states
    """)
    op.execute("""
        INSERT INTO oauth_flow_states
            (state_hash, flow_kind, user_id, bot_id, redirect_uri, payload, expires_at, created_at)
        SELECT state_hash, 'slack_user_link', principal_id, bot_id, redirect_uri,
               jsonb_build_object(
                   'tenant_id', tenant_id,
                   'expected_slack_team_id', expected_slack_team_id,
                   'nonce_hash', nonce_hash,
                   'encrypted_code_verifier', encrypted_code_verifier
               ),
               expires_at, created_at
        FROM slack_user_link_oauth_states
    """)
    op.execute(f"""
        INSERT INTO oauth_flow_states
            (state_hash, flow_kind, user_id, server_id, credential_grant_id, redirect_uri, payload, flow_status,
             failure_reason, expires_at, consumed_at, created_at)
        SELECT {_HASH.format(column="state")}, 'mcp_server', user_id, server_id, credential_grant_id, redirect_uri,
               encrypted_payload, flow_status, failure_reason, expires_at, consumed_at, created_at
        FROM mcp_oauth_states
    """)
    op.execute(f"""
        INSERT INTO oauth_flow_states
            (state_hash, flow_kind, user_id, provider_id, redirect_uri, payload, expires_at, consumed_at, created_at)
        SELECT {_HASH.format(column="state")}, 'connection', user_id, provider_id, redirect_uri,
               jsonb_build_object(
                   'requested_capabilities', requested_capabilities,
                   'requested_scopes', requested_scopes,
                   'completion_url', completion_url,
                   'verifier_ciphertext', verifier_ciphertext,
                   'key_id', key_id
               ),
               expires_at, consumed_at, created_at
        FROM connection_oauth_states
    """)

    op.drop_table("slack_oauth_states")
    op.drop_table("slack_user_link_oauth_states")
    op.drop_table("mcp_oauth_states")
    op.drop_table("connection_oauth_states")


def downgrade() -> None:
    op.create_table(
        "slack_oauth_states",
        sa.Column("state", sa.String(512), primary_key=True),
        sa.Column("bot_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("slack_bots.id"), nullable=False),
        sa.Column("admin_user_id", sa.String(255), nullable=False),
        sa.Column("redirect_uri", sa.String(2048), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_slack_oauth_states_expires", "slack_oauth_states", ["expires_at"])

    op.create_table(
        "slack_user_link_oauth_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("state_hash", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.String(255), nullable=False),
        sa.Column("principal_id", sa.String(255), nullable=False),
        sa.Column(
            "bot_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("slack_bots.id", ondelete="CASCADE", name="fk_slack_user_link_state_bot"),
            nullable=False,
        ),
        sa.Column("expected_slack_team_id", sa.String(64), nullable=False),
        sa.Column("redirect_uri", sa.String(2048), nullable=False),
        sa.Column("nonce_hash", sa.String(64), nullable=False),
        sa.Column("encrypted_code_verifier", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "state_hash = btrim(state_hash) AND length(state_hash) = 64", name="ck_slack_link_state_hash"
        ),
        sa.CheckConstraint("tenant_id = btrim(tenant_id) AND tenant_id <> ''", name="ck_slack_link_state_tenant"),
        sa.CheckConstraint(
            "principal_id = btrim(principal_id) AND principal_id LIKE 'afp:v1:human:%'",
            name="ck_slack_link_state_principal",
        ),
        sa.CheckConstraint(
            "expected_slack_team_id = btrim(expected_slack_team_id) AND expected_slack_team_id <> ''",
            name="ck_slack_link_state_team",
        ),
        sa.CheckConstraint(
            "redirect_uri = btrim(redirect_uri) AND redirect_uri <> ''", name="ck_slack_link_state_redirect"
        ),
        sa.CheckConstraint(
            "nonce_hash = btrim(nonce_hash) AND length(nonce_hash) = 64", name="ck_slack_link_nonce_hash"
        ),
        sa.UniqueConstraint("state_hash", name="uq_slack_user_link_oauth_state_hash"),
    )
    op.create_index("idx_slack_user_link_oauth_states_expires", "slack_user_link_oauth_states", ["expires_at"])

    op.create_table(
        "mcp_oauth_states",
        sa.Column("state", sa.String(255), primary_key=True),
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("credential_grant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("credential_scope", sa.String(16), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=True),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("encrypted_payload", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("flow_status", sa.String(16), nullable=False),
        sa.Column("failure_reason", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("credential_scope IN ('tenant', 'user')", name="check_mcp_oauth_states_scope"),
        sa.CheckConstraint(
            "flow_status IN ('pending', 'completed', 'failed')", name="check_mcp_oauth_states_flow_status"
        ),
        sa.CheckConstraint(
            "(credential_scope = 'tenant' AND user_id IS NULL) OR "
            "(credential_scope = 'user' AND user_id IS NOT NULL AND user_id = btrim(user_id) AND user_id <> '')",
            name="check_mcp_oauth_states_user_scope",
        ),
    )
    op.create_index("idx_mcp_oauth_states_expires_at", "mcp_oauth_states", ["expires_at"])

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
        sa.CheckConstraint("user_id = btrim(user_id) AND user_id <> ''", name="check_connection_oauth_states_user"),
        sa.CheckConstraint(
            "jsonb_typeof(requested_capabilities) = 'array' AND jsonb_typeof(requested_scopes) = 'array'",
            name="check_connection_oauth_states_arrays",
        ),
    )
    op.create_index("idx_connection_oauth_states_expires_at", "connection_oauth_states", ["expires_at"])

    # Only the user-link table was keyed by the hash; the raw states of the other kinds cannot be recovered.
    op.execute("""
        INSERT INTO slack_user_link_oauth_states
            (state_hash, tenant_id, principal_id, bot_id, expected_slack_team_id, redirect_uri, nonce_hash,
             encrypted_code_verifier, expires_at, created_at)
        SELECT state_hash, payload->>'tenant_id', user_id, bot_id, payload->>'expected_slack_team_id', redirect_uri,
               payload->>'nonce_hash', payload->>'encrypted_code_verifier', expires_at, created_at
        FROM oauth_flow_states
        WHERE flow_kind = 'slack_user_link' AND consumed_at IS NULL
    """)
    op.drop_table("oauth_flow_states")
