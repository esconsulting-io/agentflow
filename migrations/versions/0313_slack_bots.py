"""Bind Slack applications to agents and isolate their workspace state."""

import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0313_slack_bots"
down_revision = "0309_delegated_children_index"
branch_labels = None
depends_on = None
backward_compatible = False

DEFAULT_BOT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "agentflow:slack:default"))
_BOT_TABLES = ("slack_installations", "slack_oauth_states", "slack_event_receipts", "slack_thread_bindings")


def upgrade() -> None:
    op.create_table(
        "slack_bots",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("commands", JSONB(), nullable=False, server_default="[]"),
        sa.Column("bot_scopes", JSONB(), nullable=False, server_default="[]"),
        sa.Column("encrypted_credentials", JSONB(), nullable=False, server_default="{}"),
        sa.Column("credentials_metadata", JSONB(), nullable=False, server_default="{}"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_tested_at", sa.DateTime(timezone=True)),
        sa.Column("last_test_error", sa.Text()),
        sa.Column("created_by_user_id", sa.String(255)),
        sa.Column("updated_by_user_id", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "uq_slack_bots_client",
        "slack_bots",
        [sa.text("(credentials_metadata->'client_id'->>'fingerprint')")],
        unique=True,
    )
    bind = op.get_bind()
    has_state = bind.execute(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM tenant_integrations WHERE integration_id='slack_agent' AND deleted_at IS NULL)
            OR EXISTS (SELECT 1 FROM slack_installations)
            OR EXISTS (SELECT 1 FROM slack_oauth_states)
            OR EXISTS (SELECT 1 FROM slack_event_receipts)
            OR EXISTS (SELECT 1 FROM slack_thread_bindings)
            OR EXISTS (SELECT 1 FROM conversations WHERE origin_type='slack_thread')
            OR EXISTS (SELECT 1 FROM persistence_outbox WHERE handler IN ('slack_event_callback','slack_interactivity'))
    """)
    ).scalar_one()
    if has_state:
        agent_id = bind.execute(sa.text("SELECT id FROM agents WHERE name='MainAgent'")).scalar_one()
        bind.execute(
            sa.text("INSERT INTO slack_bots (id,agent_id,name) VALUES (:id,:agent,'Default Slack bot')"),
            {"id": DEFAULT_BOT_ID, "agent": agent_id},
        )
        bind.execute(
            sa.text("""
            UPDATE slack_bots AS b SET encrypted_credentials=i.encrypted_credentials,
                credentials_metadata=i.credentials_metadata, is_active=i.is_active,
                last_tested_at=i.last_tested_at, last_test_error=i.last_test_error,
                created_by_user_id=i.created_by_user_id, updated_by_user_id=i.updated_by_user_id
            FROM tenant_integrations AS i
            WHERE b.id=CAST(:id AS uuid) AND i.integration_id='slack_agent' AND i.deleted_at IS NULL
        """),
            {"id": DEFAULT_BOT_ID},
        )
    bind.execute(
        sa.text("""
            UPDATE conversations SET origin_id='slack-bot:' || :id || ':' || origin_id,
                origin_metadata=COALESCE(origin_metadata, '{}'::jsonb) ||
                    jsonb_build_object('slack_bot_id', CAST(:id AS text))
            WHERE origin_type='slack_thread' AND origin_id IS NOT NULL
        """),
        {"id": DEFAULT_BOT_ID},
    )
    bind.execute(
        sa.text("""
            UPDATE persistence_outbox SET payload=payload || jsonb_build_object('bot_id', CAST(:id AS text))
            WHERE handler IN ('slack_event_callback','slack_interactivity')
        """),
        {"id": DEFAULT_BOT_ID},
    )
    for table in _BOT_TABLES:
        op.add_column(table, sa.Column("bot_id", UUID(as_uuid=True), nullable=True))
        bind.execute(sa.text(f"UPDATE {table} SET bot_id=CAST(:id AS uuid)"), {"id": DEFAULT_BOT_ID})
        op.alter_column(table, "bot_id", nullable=False)
        op.create_foreign_key(f"fk_{table}_bot", table, "slack_bots", ["bot_id"], ["id"])
    op.drop_index("uq_slack_installations_team", table_name="slack_installations")
    op.create_index("uq_slack_installations_bot_team", "slack_installations", ["bot_id", "slack_team_id"], unique=True)
    op.drop_index("uq_slack_event_receipts_event", table_name="slack_event_receipts")
    op.create_index(
        "uq_slack_event_receipts_event",
        "slack_event_receipts",
        ["bot_id", "slack_team_id", "slack_event_id"],
        unique=True,
    )
    op.drop_index("uq_slack_thread_bindings_active_thread", table_name="slack_thread_bindings")
    op.create_index(
        "uq_slack_thread_bindings_active_thread",
        "slack_thread_bindings",
        ["bot_id", "slack_team_id", "slack_channel_id", "slack_thread_ts"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM slack_bots LIMIT 1")).first() is not None:
        raise RuntimeError("Cannot discard Slack bot bindings or credentials; disable bots without dropping their data")
    op.drop_index("uq_slack_thread_bindings_active_thread", table_name="slack_thread_bindings")
    op.create_index(
        "uq_slack_thread_bindings_active_thread",
        "slack_thread_bindings",
        ["slack_team_id", "slack_channel_id", "slack_thread_ts"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.drop_index("uq_slack_event_receipts_event", table_name="slack_event_receipts")
    op.create_index(
        "uq_slack_event_receipts_event", "slack_event_receipts", ["slack_team_id", "slack_event_id"], unique=True
    )
    op.drop_index("uq_slack_installations_bot_team", table_name="slack_installations")
    op.create_index("uq_slack_installations_team", "slack_installations", ["slack_team_id"], unique=True)
    for table in reversed(_BOT_TABLES):
        op.drop_column(table, "bot_id")
    op.drop_index("uq_slack_bots_client", table_name="slack_bots")
    op.drop_table("slack_bots")
