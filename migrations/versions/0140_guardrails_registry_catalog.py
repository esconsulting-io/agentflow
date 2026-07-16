"""Guardrails registry catalog + agent_guardrails junction.

Moves guardrail configuration off the tenant-global ``tenant_config.guardrails``
JSONB blob and onto a first-class per-tenant catalog table (``guardrails``) plus
a per-agent junction (``agent_guardrails``), mirroring how tools and artifacts
work. Behavior-preserving: existing JSONB overrides are backfilled into the
catalog, and the junction is seeded but not yet read by enforcement.

Revision ID: 0140_guardrails_registry_catalog
Revises: 0138_artifact_availability_assignment_authority
Create Date: 2026-07-16
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0140_guardrails_registry_catalog"
down_revision = "0138_artifact_availability_assignment_authority"
branch_labels = None
depends_on = None


def _load_definitions() -> list:
    from framework.guardrails.definitions import load_guardrail_definitions

    return load_guardrail_definitions()


def upgrade() -> None:
    op.create_table(
        "guardrails",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("description", sa.String(1024), nullable=False, server_default=""),
        sa.Column("type", sa.String(64), nullable=False, server_default="policy_evaluator"),
        sa.Column("policy", sa.Text(), nullable=False),
        sa.Column("model", sa.String(255), nullable=False),
        sa.Column("allowed_models", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("replacement_message", sa.Text(), nullable=False),
        sa.Column("cadence", sa.String(32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("available_in_catalog", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_custom", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("default_policy", sa.Text(), nullable=False),
        sa.Column("default_model", sa.String(255), nullable=False),
        sa.Column("default_replacement_message", sa.Text(), nullable=False),
        sa.Column("default_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("updated_by_user_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.CheckConstraint("slug ~ '^[a-z0-9_]+$'", name="check_guardrails_slug"),
        sa.CheckConstraint("cadence IN ('every_turn', 'first_message')", name="check_guardrails_cadence"),
        sa.CheckConstraint("jsonb_typeof(allowed_models) = 'array'", name="check_guardrails_allowed_models_array"),
    )
    op.create_index("idx_guardrails_slug", "guardrails", ["slug"], unique=True)
    op.create_index("idx_guardrails_available_active", "guardrails", ["available_in_catalog", "is_active"])
    op.create_index("idx_guardrails_is_active", "guardrails", ["is_active"])

    op.create_table(
        "agent_guardrails",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "guardrail_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("guardrails.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("assignment_source", sa.String(32), nullable=False, server_default="user"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "assignment_source IN ('system_default', 'user')",
            name="check_agent_guardrails_assignment_source",
        ),
        sa.CheckConstraint("jsonb_typeof(config) = 'object'", name="check_agent_guardrails_config_object"),
    )
    op.create_index("idx_agent_guardrails_agent", "agent_guardrails", ["agent_id"])
    op.create_index("idx_agent_guardrails_guardrail", "agent_guardrails", ["guardrail_id"])
    op.create_index("idx_agent_guardrails_active", "agent_guardrails", ["is_active"])

    _backfill_catalog()

    op.drop_constraint("check_tenant_config_guardrails_object", "tenant_config", type_="check")
    op.drop_column("tenant_config", "guardrails")


def _backfill_catalog() -> None:
    """Merge existing ``tenant_config.guardrails`` overrides over registry defaults."""
    bind = op.get_bind()

    stored = bind.execute(sa.text("SELECT guardrails FROM tenant_config LIMIT 1")).scalar()
    overrides = stored if isinstance(stored, dict) else {}

    definitions = _load_definitions()
    all_agent_ids = [row.id for row in bind.execute(sa.text("SELECT id FROM agents WHERE is_active = true")).fetchall()]

    for definition in definitions:
        override = overrides.get(definition.slug)
        override = override if isinstance(override, dict) else None
        policy = str(override["policy"]) if override and "policy" in override else definition.default_policy
        model = str(override["model"]) if override and "model" in override else definition.default_model
        replacement_message = (
            str(override["replacement_message"])
            if override and "replacement_message" in override
            else definition.default_replacement_message
        )
        enabled = bool(override["enabled"]) if override and "enabled" in override else definition.default_enabled
        is_custom = override is not None

        bind.execute(
            sa.text(
                """
                INSERT INTO guardrails (
                    id, slug, label, description, type,
                    policy, model, allowed_models, replacement_message, cadence,
                    enabled, available_in_catalog, is_custom,
                    default_policy, default_model, default_replacement_message, default_enabled,
                    is_active
                )
                VALUES (
                    CAST(:id AS uuid), :slug, :label, :description, :type,
                    :policy, :model, CAST(:allowed_models AS jsonb), :replacement_message, :cadence,
                    :enabled, true, :is_custom,
                    :default_policy, :default_model, :default_replacement_message, :default_enabled,
                    true
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": definition.id,
                "slug": definition.slug,
                "label": definition.label,
                "description": definition.description,
                "type": definition.guardrail_type,
                "policy": policy,
                "model": model,
                "allowed_models": json.dumps(list(definition.allowed_models)),
                "replacement_message": replacement_message,
                "cadence": definition.cadence,
                "enabled": enabled,
                "is_custom": is_custom,
                "default_policy": definition.default_policy,
                "default_model": definition.default_model,
                "default_replacement_message": definition.default_replacement_message,
                "default_enabled": definition.default_enabled,
            },
        )

        for agent_id in all_agent_ids:
            bind.execute(
                sa.text(
                    """
                    INSERT INTO agent_guardrails (agent_id, guardrail_id, is_active, assignment_source)
                    VALUES (:agent_id, CAST(:guardrail_id AS uuid), true, 'system_default')
                    ON CONFLICT (agent_id, guardrail_id) DO NOTHING
                    """
                ),
                {"agent_id": agent_id, "guardrail_id": definition.id},
            )


def downgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column(
            "guardrails",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "check_tenant_config_guardrails_object",
        "tenant_config",
        "jsonb_typeof(guardrails) = 'object'",
    )

    # Rebuild the JSONB override blob from customized catalog rows so a
    # downgrade preserves operator edits.
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT slug, policy, model, replacement_message, enabled "
            "FROM guardrails WHERE is_custom = true AND is_active = true"
        )
    ).fetchall()
    overrides = {
        row.slug: {
            "policy": row.policy,
            "replacement_message": row.replacement_message,
            "model": row.model,
            "enabled": row.enabled,
        }
        for row in rows
    }
    bind.execute(
        sa.text("UPDATE tenant_config SET guardrails = CAST(:overrides AS jsonb)"),
        {"overrides": json.dumps(overrides)},
    )

    op.drop_table("agent_guardrails")
    op.drop_table("guardrails")
