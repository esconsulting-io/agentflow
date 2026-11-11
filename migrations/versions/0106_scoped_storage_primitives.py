"""Add scoped storage primitives for plugin migration.

Revision ID: 0106_scoped_storage_primitives
Revises: 0105_repair_goal_foundation_schema
Create Date: 2026-06-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0106_scoped_storage_primitives"
down_revision = "0105_repair_goal_foundation_schema"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))

    op.create_table(
        "tenant_mappings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("external_scope_type", sa.String(length=64), nullable=False),
        sa.Column("external_scope_id", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("agentflow_tenant", sa.String(length=63), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "external_scope_type",
            "external_scope_id",
            name="uq_tenant_mappings_provider_external_scope",
        ),
    )
    op.create_index("ix_tenant_mappings_provider", "tenant_mappings", ["provider"])
    op.create_index(
        "ix_tenant_mappings_external_scope",
        "tenant_mappings",
        ["provider", "external_scope_type", "external_scope_id"],
    )
    op.create_index("ix_tenant_mappings_agentflow_tenant", "tenant_mappings", ["agentflow_tenant"])

    op.create_table(
        "scoped_config_overrides",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("scope_type", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("override_document", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("updated_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "jsonb_typeof(override_document) = 'object'",
            name="check_scoped_config_overrides_document_object",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "scope_type",
            "scope_id",
            name="uq_scoped_config_overrides_provider_scope",
        ),
    )
    op.create_index("ix_scoped_config_overrides_provider", "scoped_config_overrides", ["provider"])
    op.create_index(
        "ix_scoped_config_overrides_scope",
        "scoped_config_overrides",
        ["provider", "scope_type", "scope_id"],
    )
    op.create_index("ix_scoped_config_overrides_updated", "scoped_config_overrides", ["updated_at"])

    op.create_table(
        "scoped_resource_bindings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("scope_type", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=255), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=255), nullable=False),
        sa.Column("binding_action", sa.String(length=32), nullable=False, server_default="add"),
        sa.Column("binding_document", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("inheritance_policy", sa.String(length=64), nullable=False, server_default="inherit"),
        sa.Column(
            "included_external_scope_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "excluded_external_scope_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "binding_action IN ('add', 'remove', 'override')",
            name="check_scoped_resource_bindings_action",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(binding_document) = 'object'",
            name="check_scoped_resource_bindings_document_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(included_external_scope_ids) = 'array'",
            name="check_scoped_resource_bindings_included_array",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(excluded_external_scope_ids) = 'array'",
            name="check_scoped_resource_bindings_excluded_array",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "scope_type",
            "scope_id",
            "resource_type",
            "resource_id",
            name="uq_scoped_resource_bindings_provider_scope_resource",
        ),
    )
    op.create_index(
        "ix_scoped_resource_bindings_scope",
        "scoped_resource_bindings",
        ["provider", "scope_type", "scope_id"],
    )
    op.create_index(
        "ix_scoped_resource_bindings_resource",
        "scoped_resource_bindings",
        ["provider", "resource_type", "resource_id"],
    )
    op.create_index(
        "ix_scoped_resource_bindings_inheritance_policy",
        "scoped_resource_bindings",
        ["inheritance_policy"],
    )


def downgrade() -> None:
    op.drop_index("ix_scoped_resource_bindings_inheritance_policy", table_name="scoped_resource_bindings")
    op.drop_index("ix_scoped_resource_bindings_resource", table_name="scoped_resource_bindings")
    op.drop_index("ix_scoped_resource_bindings_scope", table_name="scoped_resource_bindings")
    op.drop_table("scoped_resource_bindings")

    op.drop_index("ix_scoped_config_overrides_updated", table_name="scoped_config_overrides")
    op.drop_index("ix_scoped_config_overrides_scope", table_name="scoped_config_overrides")
    op.drop_index("ix_scoped_config_overrides_provider", table_name="scoped_config_overrides")
    op.drop_table("scoped_config_overrides")

    op.drop_index("ix_tenant_mappings_agentflow_tenant", table_name="tenant_mappings")
    op.drop_index("ix_tenant_mappings_external_scope", table_name="tenant_mappings")
    op.drop_index("ix_tenant_mappings_provider", table_name="tenant_mappings")
    op.drop_table("tenant_mappings")
