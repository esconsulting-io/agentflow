"""Add Slack Agent integration persistence.

Revision ID: 0074_slack_agent_integrations
Revises: 0073_add_wiki_pages
Create Date: 2026-05-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0074_slack_agent_integrations"
down_revision = "0073_add_wiki_pages"
branch_labels = None
depends_on = None
backward_compatible = False


_ORIGIN_TYPES_WITH_SLACK = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
)

_ORIGIN_TYPES_WITHOUT_SLACK = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
)


def _replace_conversation_origin_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check")
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        f"origin_type IS NULL OR origin_type IN {origin_types!r}",
    )


def upgrade() -> None:
    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))
    _replace_conversation_origin_constraint(_ORIGIN_TYPES_WITH_SLACK)

    op.create_table(
        "slack_oauth_states",
        sa.Column("state", sa.String(length=512), nullable=False),
        sa.Column("tenant_id", sa.String(length=255), nullable=False),
        sa.Column("admin_user_id", sa.String(length=255), nullable=False),
        sa.Column("redirect_uri", sa.String(length=2048), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("state"),
    )
    op.create_index("idx_slack_oauth_states_expires", "slack_oauth_states", ["expires_at"])

    op.create_table(
        "slack_installations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("slack_team_id", sa.String(length=64), nullable=False),
        sa.Column("slack_team_name", sa.String(length=255), nullable=True),
        sa.Column("slack_enterprise_id", sa.String(length=64), nullable=True),
        sa.Column("slack_enterprise_name", sa.String(length=255), nullable=True),
        sa.Column("app_id", sa.String(length=64), nullable=True),
        sa.Column("bot_user_id", sa.String(length=64), nullable=True),
        sa.Column("installed_by_slack_user_id", sa.String(length=64), nullable=True),
        sa.Column("installed_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("encrypted_bot_token", sa.Text(), nullable=False),
        sa.Column("encrypted_user_token", sa.Text(), nullable=True),
        sa.Column("bot_token_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("bot_token_last_four", sa.String(length=16), nullable=True),
        sa.Column("user_token_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("user_token_last_four", sa.String(length=16), nullable=True),
        sa.Column("bot_scopes", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("user_scopes", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("incoming_webhook", postgresql.JSONB(), nullable=True),
        sa.Column("response_metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_slack_installations_team", "slack_installations", ["slack_team_id"], unique=True)
    op.create_index("idx_slack_installations_enabled", "slack_installations", ["is_enabled"])

    op.create_table(
        "slack_user_links",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("slack_team_id", sa.String(length=64), nullable=False),
        sa.Column("slack_user_id", sa.String(length=64), nullable=False),
        sa.Column("auth0_user_id", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("linked_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_slack_user_links_active_user",
        "slack_user_links",
        ["slack_team_id", "slack_user_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.create_index("idx_slack_user_links_auth0_user", "slack_user_links", ["auth0_user_id"])
    op.create_index("idx_slack_user_links_email", "slack_user_links", ["slack_team_id", "email"])

    op.create_table(
        "slack_event_receipts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("slack_team_id", sa.String(length=64), nullable=False),
        sa.Column("slack_event_id", sa.String(length=255), nullable=False),
        sa.Column("slack_event_type", sa.String(length=128), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("processing_status", sa.String(length=32), nullable=False, server_default="received"),
        sa.Column("error_info", postgresql.JSONB(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "processing_status IN ('received', 'processing', 'processed', 'failed', 'ignored')",
            name="check_slack_event_receipt_status",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_slack_event_receipts_event",
        "slack_event_receipts",
        ["slack_team_id", "slack_event_id"],
        unique=True,
    )
    op.create_index(
        "idx_slack_event_receipts_status",
        "slack_event_receipts",
        ["processing_status", "received_at"],
    )

    op.create_table(
        "slack_thread_bindings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("slack_team_id", sa.String(length=64), nullable=False),
        sa.Column("slack_channel_id", sa.String(length=64), nullable=False),
        sa.Column("slack_thread_ts", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("created_by_slack_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("last_slack_message_ts", sa.String(length=64), nullable=True),
        sa.Column("last_agent_message_ts", sa.String(length=64), nullable=True),
        sa.Column("extra_metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_slack_thread_bindings_active_thread",
        "slack_thread_bindings",
        ["slack_team_id", "slack_channel_id", "slack_thread_ts"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index(
        "uq_slack_thread_bindings_active_conversation",
        "slack_thread_bindings",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index("idx_slack_thread_bindings_conversation", "slack_thread_bindings", ["conversation_id"])


def downgrade() -> None:
    op.drop_index("idx_slack_oauth_states_expires", table_name="slack_oauth_states")
    op.drop_table("slack_oauth_states")

    op.drop_index("idx_slack_thread_bindings_conversation", table_name="slack_thread_bindings")
    op.drop_index("uq_slack_thread_bindings_active_conversation", table_name="slack_thread_bindings")
    op.drop_index("uq_slack_thread_bindings_active_thread", table_name="slack_thread_bindings")
    op.drop_table("slack_thread_bindings")

    op.drop_index("idx_slack_event_receipts_status", table_name="slack_event_receipts")
    op.drop_index("uq_slack_event_receipts_event", table_name="slack_event_receipts")
    op.drop_table("slack_event_receipts")

    op.drop_index("idx_slack_user_links_email", table_name="slack_user_links")
    op.drop_index("idx_slack_user_links_auth0_user", table_name="slack_user_links")
    op.drop_index("uq_slack_user_links_active_user", table_name="slack_user_links")
    op.drop_table("slack_user_links")

    op.drop_index("idx_slack_installations_enabled", table_name="slack_installations")
    op.drop_index("uq_slack_installations_team", table_name="slack_installations")
    op.drop_table("slack_installations")

    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET origin_metadata = COALESCE(origin_metadata, '{}'::jsonb)
                    || jsonb_build_object('pre_downgrade_origin_type', origin_type),
                origin_type = 'embedded_chat'
            WHERE origin_type = 'slack_thread'
            """
        )
    )
    _replace_conversation_origin_constraint(_ORIGIN_TYPES_WITHOUT_SLACK)
