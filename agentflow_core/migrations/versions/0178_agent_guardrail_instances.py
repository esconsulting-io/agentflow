"""Materialize per-agent guardrail instances.

Revision ID: 0178_agent_guardrail_instances
Revises: 0177_custom_api_integrations
Create Date: 2026-08-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0178_agent_guardrail_instances"
down_revision = "0177_custom_api_integrations"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    bind = op.get_bind()
    orphan_count = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM agent_guardrails AS assignment
            LEFT JOIN guardrails AS guardrail ON guardrail.id = assignment.guardrail_id
            WHERE guardrail.id IS NULL
            """
        )
    ).scalar_one()
    if orphan_count:
        raise RuntimeError(
            f"0178 cannot snapshot orphaned agent_guardrails rows; repair {orphan_count} rows before migrating"
        )

    op.add_column(
        "agent_guardrails",
        sa.Column(
            "instance_id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=True,
        ),
    )
    for column in (
        sa.Column("guardrail_slug", sa.String(length=64), nullable=True),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("stage", sa.String(length=16), nullable=True),
        sa.Column("execution_mode", sa.String(length=16), nullable=True),
        sa.Column("evaluator_type", sa.String(length=16), nullable=True),
        sa.Column("policy", sa.Text(), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("allowed_models", postgresql.JSONB(), nullable=True),
        sa.Column("config", postgresql.JSONB(), nullable=True),
        sa.Column("replacement_message", sa.Text(), nullable=True),
        sa.Column("cadence", sa.String(length=32), nullable=True),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("updated_by_user_id", sa.String(length=255), nullable=True),
    ):
        op.add_column("agent_guardrails", column)

    bind.execute(
        sa.text(
            """
            UPDATE agent_guardrails AS assignment
            SET
                instance_id = COALESCE(assignment.instance_id, gen_random_uuid()),
                guardrail_slug = guardrail.slug,
                label = guardrail.label,
                description = guardrail.description,
                stage = guardrail.stage,
                execution_mode = guardrail.execution_mode,
                evaluator_type = guardrail.evaluator_type,
                policy = guardrail.policy,
                model = guardrail.model,
                allowed_models = guardrail.allowed_models,
                config = guardrail.config,
                replacement_message = guardrail.replacement_message,
                cadence = guardrail.cadence,
                created_by_user_id = NULL,
                updated_by_user_id = NULL
            FROM guardrails AS guardrail
            WHERE guardrail.id = assignment.guardrail_id
            """
        )
    )

    # The assignment keeps a catalog id for lineage, but its runtime and
    # editable fields are now self-contained. Do not let deleting a catalog
    # row cascade-delete an agent-owned instance.
    op.drop_constraint("agent_guardrails_guardrail_id_fkey", "agent_guardrails", type_="foreignkey")
    op.create_foreign_key(
        "fk_agent_guardrails_guardrail_id",
        "agent_guardrails",
        "guardrails",
        ["guardrail_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    for column in (
        "instance_id",
        "guardrail_slug",
        "label",
        "description",
        "stage",
        "execution_mode",
        "evaluator_type",
        "allowed_models",
        "config",
        "replacement_message",
        "cadence",
    ):
        op.alter_column("agent_guardrails", column, nullable=False)

    op.create_index("uq_agent_guardrails_instance_id", "agent_guardrails", ["instance_id"], unique=True)
    op.create_check_constraint(
        "check_agent_guardrails_stage",
        "agent_guardrails",
        "stage IN ('prompt', 'response')",
    )
    op.create_check_constraint(
        "check_agent_guardrails_execution_mode",
        "agent_guardrails",
        "execution_mode IN ('blocking', 'background')",
    )
    op.create_check_constraint(
        "check_agent_guardrails_evaluator_type",
        "agent_guardrails",
        "evaluator_type IN ('llm', 'deterministic')",
    )
    op.create_check_constraint(
        "check_agent_guardrails_cadence",
        "agent_guardrails",
        "cadence IN ('every_turn', 'first_message')",
    )
    op.create_check_constraint(
        "check_agent_guardrails_allowed_models_array",
        "agent_guardrails",
        "jsonb_typeof(allowed_models) = 'array'",
    )
    op.create_check_constraint(
        "check_agent_guardrails_config_object",
        "agent_guardrails",
        "jsonb_typeof(config) = 'object'",
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM agent_guardrails LIMIT 1")).first() is not None:
        raise RuntimeError("0178_agent_guardrail_instances is irreversible while agent guardrail instances exist")
    op.drop_constraint("fk_agent_guardrails_guardrail_id", "agent_guardrails", type_="foreignkey")
    op.create_foreign_key(
        "agent_guardrails_guardrail_id_fkey",
        "agent_guardrails",
        "guardrails",
        ["guardrail_id"],
        ["id"],
        ondelete="CASCADE",
    )
    for name in (
        "check_agent_guardrails_config_object",
        "check_agent_guardrails_allowed_models_array",
        "check_agent_guardrails_cadence",
        "check_agent_guardrails_evaluator_type",
        "check_agent_guardrails_execution_mode",
        "check_agent_guardrails_stage",
    ):
        op.drop_constraint(name, "agent_guardrails", type_="check")
    op.drop_index("uq_agent_guardrails_instance_id", table_name="agent_guardrails")
    for column in (
        "updated_by_user_id",
        "created_by_user_id",
        "cadence",
        "replacement_message",
        "allowed_models",
        "config",
        "model",
        "policy",
        "evaluator_type",
        "execution_mode",
        "stage",
        "description",
        "label",
        "guardrail_slug",
        "instance_id",
    ):
        op.drop_column("agent_guardrails", column)
