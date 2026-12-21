"""Add per-agent MCP server exposures, their OAuth grants, and ask_agent runs.

Only creates three new tables. No existing table is altered; the foreign key to ``agents`` takes a brief
SHARE ROW EXCLUSIVE lock on ``agents`` while the constraint is created, bounded by ``lock_timeout``.

Revision ID: 0375_agent_mcp_exposures
Revises: 0374_shared_alpha
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0375_agent_mcp_exposures"
down_revision = "0374_shared_alpha"
branch_labels = None
depends_on = None
backward_compatible = True

_AGENT_MCP_TOOLS = (
    "get_prompt",
    "list_skills",
    "get_skill",
    "list_knowledgebases",
    "search_knowledgebase",
    "read_knowledgebase_document",
    "ask_agent",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "agent_mcp_exposures",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("public_id", sa.String(32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("enabled_tools", postgresql.JSONB(), nullable=False),
        sa.Column("server_name", sa.String(64), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.String(255), nullable=False),
        sa.Column("updated_by_user_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("public_id", name="uq_agent_mcp_exposures_public_id"),
        sa.CheckConstraint(
            "public_id ~ '^agx_[A-Za-z0-9_-]{22}$'",
            name="check_agent_mcp_exposures_public_id",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(enabled_tools) = 'array'",
            name="check_agent_mcp_exposures_enabled_tools_array",
        ),
        sa.CheckConstraint(
            f"enabled_tools <@ '{json.dumps(list(_AGENT_MCP_TOOLS))}'::jsonb",
            name="check_agent_mcp_exposures_enabled_tools_known",
        ),
        sa.CheckConstraint(
            "server_name ~ '^[a-z0-9][a-z0-9_-]{0,63}$'",
            name="check_agent_mcp_exposures_server_name",
        ),
    )
    op.create_table(
        "agent_mcp_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agent_mcp_exposures.agent_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("public_id", sa.String(32), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("user_email", sa.String(320), nullable=True),
        sa.Column("user_name", sa.String(255), nullable=True),
        sa.Column("user_permissions", postgresql.JSONB(), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("client_name", sa.String(255), nullable=True),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("scope", sa.String(255), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=True),
        sa.Column("code_challenge", sa.String(128), nullable=True),
        sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_token_hash", sa.String(64), nullable=True),
        sa.Column("previous_refresh_token_hash", sa.String(64), nullable=True),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
        # The user's Auth0 refresh token (encrypted with ENCRYPTION_KEY), used only to mint the user's own host
        # application API token for ask_agent runs. Cleared whenever the grant is revoked.
        sa.Column("upstream_refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("code_hash", name="uq_agent_mcp_grants_code_hash"),
        sa.UniqueConstraint("refresh_token_hash", name="uq_agent_mcp_grants_refresh_token_hash"),
        sa.CheckConstraint(
            "jsonb_typeof(user_permissions) = 'array'",
            name="check_agent_mcp_grants_user_permissions_array",
        ),
    )
    op.create_index("ix_agent_mcp_grants_agent_id", "agent_mcp_grants", ["agent_id"])
    op.create_index("ix_agent_mcp_grants_user_id", "agent_mcp_grants", ["user_id"])
    op.create_index(
        "ix_agent_mcp_grants_previous_refresh_token_hash", "agent_mcp_grants", ["previous_refresh_token_hash"]
    )
    op.create_table(
        "agent_mcp_runs",
        # Also the chat message_id, so a retried turn is the same turn in core's own dedupe.
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "grant_id",
            sa.String(36),
            sa.ForeignKey("agent_mcp_grants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.String(255), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="check_agent_mcp_runs_status",
        ),
    )
    op.create_index("ix_agent_mcp_runs_grant_request_key", "agent_mcp_runs", ["grant_id", "request_key"])


def downgrade() -> None:
    op.drop_index("ix_agent_mcp_runs_grant_request_key", table_name="agent_mcp_runs")
    op.drop_table("agent_mcp_runs")
    op.drop_index("ix_agent_mcp_grants_previous_refresh_token_hash", table_name="agent_mcp_grants")
    op.drop_index("ix_agent_mcp_grants_user_id", table_name="agent_mcp_grants")
    op.drop_index("ix_agent_mcp_grants_agent_id", table_name="agent_mcp_grants")
    op.drop_table("agent_mcp_grants")
    op.drop_table("agent_mcp_exposures")
