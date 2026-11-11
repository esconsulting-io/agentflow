"""Generalize guardrails across stages, execution modes, and evaluators.

Revision ID: 0155_generalized_guardrails
Revises: 0154_hide_unpublished_website_sources
Create Date: 2026-07-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0155_generalized_guardrails"
down_revision = "0154_hide_unpublished_website_sources"
branch_labels = None
depends_on = None
backward_compatible = False

_MAXIMUM_RESPONSE_LENGTH_ID = "cb0360d4-db30-5dd6-acc0-8c5979513ae5"


def upgrade() -> None:
    bind = op.get_bind()
    op.add_column(
        "guardrails",
        sa.Column("stage", sa.String(length=16), nullable=False, server_default="prompt"),
    )
    op.add_column(
        "guardrails",
        sa.Column("execution_mode", sa.String(length=16), nullable=False, server_default="background"),
    )
    op.add_column(
        "guardrails",
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "guardrails",
        sa.Column("default_config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "guardrails",
        sa.Column("default_cadence", sa.String(length=32), nullable=True),
    )
    op.execute("UPDATE guardrails SET default_cadence = cadence")
    op.alter_column("guardrails", "default_cadence", existing_type=sa.String(length=32), nullable=False)
    op.execute("UPDATE guardrails SET type = 'llm' WHERE type = 'policy_evaluator'")
    op.alter_column("guardrails", "type", server_default="llm")
    op.alter_column(
        "guardrails",
        "type",
        new_column_name="evaluator_type",
        existing_type=sa.String(length=64),
        existing_nullable=False,
    )
    op.alter_column("guardrails", "policy", existing_type=sa.Text(), nullable=True)
    op.alter_column("guardrails", "model", existing_type=sa.String(length=255), nullable=True)
    op.alter_column("guardrails", "default_policy", existing_type=sa.Text(), nullable=True)
    op.alter_column("guardrails", "default_model", existing_type=sa.String(length=255), nullable=True)

    op.create_check_constraint("check_guardrails_stage", "guardrails", "stage IN ('prompt', 'response')")
    op.create_check_constraint(
        "check_guardrails_execution_mode",
        "guardrails",
        "execution_mode IN ('blocking', 'background')",
    )
    op.create_check_constraint(
        "check_guardrails_evaluator_type",
        "guardrails",
        "evaluator_type IN ('llm', 'deterministic')",
    )
    op.create_check_constraint(
        "check_guardrails_evaluator_fields",
        "guardrails",
        "(evaluator_type = 'llm' AND policy IS NOT NULL AND model IS NOT NULL "
        "AND default_policy IS NOT NULL AND default_model IS NOT NULL) "
        "OR (evaluator_type = 'deterministic' AND policy IS NULL AND model IS NULL "
        "AND default_policy IS NULL AND default_model IS NULL)",
    )
    op.create_check_constraint(
        "check_guardrails_config_object",
        "guardrails",
        "jsonb_typeof(config) = 'object'",
    )
    op.create_check_constraint(
        "check_guardrails_default_config_object",
        "guardrails",
        "jsonb_typeof(default_config) = 'object'",
    )
    op.create_check_constraint(
        "check_guardrails_default_cadence",
        "guardrails",
        "default_cadence IN ('every_turn', 'first_message')",
    )
    op.drop_constraint("check_agent_guardrails_config_object", "agent_guardrails", type_="check")
    op.drop_column("agent_guardrails", "config")

    bind.execute(
        sa.text(
            """
            INSERT INTO guardrails (
                id, slug, label, description, stage, execution_mode, evaluator_type,
                policy, model, allowed_models, config, replacement_message, cadence,
                enabled, available_in_catalog, is_custom,
                default_policy, default_model, default_config,
                default_replacement_message, default_cadence, default_enabled, is_active
            ) VALUES (
                CAST(:id AS uuid), 'maximum_response_length', 'Maximum response length',
                'Requires the final response to stay within a configured character limit.',
                'response', 'blocking', 'deterministic',
                NULL, NULL, '[]'::jsonb, '{"max_characters": 2000}'::jsonb,
                'The response could not satisfy the configured maximum length.', 'every_turn',
                false, true, false,
                NULL, NULL, '{"max_characters": 2000}'::jsonb,
                'The response could not satisfy the configured maximum length.', 'every_turn', false, true
            )
            """
        ),
        {"id": _MAXIMUM_RESPONSE_LENGTH_ID},
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO agent_guardrails (agent_id, guardrail_id, is_active, assignment_source)
            SELECT id, CAST(:guardrail_id AS uuid), true, 'system_default'
            FROM agents
            WHERE is_active = true
            """
        ),
        {"guardrail_id": _MAXIMUM_RESPONSE_LENGTH_ID},
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.add_column(
        "agent_guardrails",
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.create_check_constraint(
        "check_agent_guardrails_config_object",
        "agent_guardrails",
        "jsonb_typeof(config) = 'object'",
    )
    bind.execute(
        sa.text("DELETE FROM agent_guardrails WHERE guardrail_id = CAST(:id AS uuid)"),
        {"id": _MAXIMUM_RESPONSE_LENGTH_ID},
    )
    bind.execute(
        sa.text("DELETE FROM guardrails WHERE id = CAST(:id AS uuid)"),
        {"id": _MAXIMUM_RESPONSE_LENGTH_ID},
    )
    op.drop_constraint("check_guardrails_default_config_object", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_config_object", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_evaluator_fields", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_default_cadence", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_evaluator_type", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_execution_mode", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_stage", "guardrails", type_="check")
    op.alter_column(
        "guardrails",
        "evaluator_type",
        new_column_name="type",
        existing_type=sa.String(length=64),
        existing_nullable=False,
    )
    op.execute("UPDATE guardrails SET type = 'policy_evaluator' WHERE type = 'llm'")
    op.alter_column("guardrails", "type", server_default="policy_evaluator")
    op.alter_column("guardrails", "default_model", existing_type=sa.String(length=255), nullable=False)
    op.alter_column("guardrails", "default_policy", existing_type=sa.Text(), nullable=False)
    op.alter_column("guardrails", "model", existing_type=sa.String(length=255), nullable=False)
    op.alter_column("guardrails", "policy", existing_type=sa.Text(), nullable=False)
    op.drop_column("guardrails", "default_config")
    op.drop_column("guardrails", "default_cadence")
    op.drop_column("guardrails", "config")
    op.drop_column("guardrails", "execution_mode")
    op.drop_column("guardrails", "stage")
