"""Add admin audit events and skill revisions.

Revision ID: 0097_admin_audit_skill_revisions
Revises: 0096_latency_indexes
Create Date: 2026-06-11
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0097_admin_audit_skill_revisions"
down_revision = "0096_latency_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def _assert_prompt_block_downgrade_safe() -> None:
    dynamic_body_count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM prompt_blocks WHERE block_type = 'dynamic' AND body IS NOT NULL"))
        .scalar()
    )
    if dynamic_body_count:
        raise RuntimeError(
            "Cannot downgrade 0097 while dynamic prompt block body overrides exist. "
            "Clear those overrides before restoring ck_prompt_blocks_body_by_type."
        )


def _allow_admin_audit_table_drop() -> bool:
    return op.get_context().get_x_argument(as_dictionary=True).get("drop_admin_audit_events") == "true"


def _assert_admin_audit_downgrade_safe() -> None:
    admin_audit_event_count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM admin_audit_events")).scalar()
    if admin_audit_event_count and not _allow_admin_audit_table_drop():
        raise RuntimeError(
            "Cannot downgrade 0097 while admin audit events exist. Export or delete admin_audit_events first, "
            "or rerun with -x drop_admin_audit_events=true to explicitly allow dropping audit history."
        )


def upgrade() -> None:
    op.execute("ALTER TABLE skills ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1")
    op.execute("UPDATE skills SET revision = 1 WHERE revision IS NULL")
    op.add_column("tenant_config", sa.Column("service_tier", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        "ck_tenant_config_service_tier",
        "tenant_config",
        "service_tier IS NULL OR service_tier IN ('auto', 'default', 'flex', 'priority')",
    )
    op.add_column("prompt_blocks", sa.Column("previous", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.drop_constraint("ck_prompt_blocks_body_by_type", "prompt_blocks", type_="check")
    op.create_check_constraint(
        "ck_prompt_blocks_body_by_type",
        "prompt_blocks",
        "(block_type = 'static' AND body IS NOT NULL) OR block_type = 'dynamic'",
    )

    op.create_table(
        "admin_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("tenant_name", sa.String(length=255), nullable=False),
        sa.Column("actor_user_id", sa.String(length=255), nullable=False),
        sa.Column("actor_principal_type", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("resource_type", sa.String(length=128), nullable=False),
        sa.Column("resource_id", sa.String(length=255), nullable=False),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_index("idx_admin_audit_events_created_at", "admin_audit_events", ["created_at"])
    op.create_index(
        "idx_admin_audit_events_resource",
        "admin_audit_events",
        ["resource_type", "resource_id", "created_at"],
    )
    op.create_index("idx_admin_audit_events_action", "admin_audit_events", ["action", "created_at"])


def downgrade() -> None:
    _assert_prompt_block_downgrade_safe()
    _assert_admin_audit_downgrade_safe()

    op.drop_index("idx_admin_audit_events_action", table_name="admin_audit_events")
    op.drop_index("idx_admin_audit_events_resource", table_name="admin_audit_events")
    op.drop_index("idx_admin_audit_events_created_at", table_name="admin_audit_events")
    op.drop_table("admin_audit_events")
    op.drop_constraint("ck_prompt_blocks_body_by_type", "prompt_blocks", type_="check")
    op.create_check_constraint(
        "ck_prompt_blocks_body_by_type",
        "prompt_blocks",
        "(block_type = 'static' AND body IS NOT NULL) OR (block_type = 'dynamic' AND body IS NULL)",
    )
    op.drop_column("prompt_blocks", "previous")
    op.drop_constraint("ck_tenant_config_service_tier", "tenant_config", type_="check")
    op.drop_column("tenant_config", "service_tier")
    op.execute("ALTER TABLE skills DROP COLUMN IF EXISTS revision")
