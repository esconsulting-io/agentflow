"""Add the prompt-injection guardrail to every tenant catalog.

Revision ID: 0159_prompt_injection_guardrail
Revises: 0158_guardrail_assignment_owns_runtime
Create Date: 2026-07-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0159_prompt_injection_guardrail"
down_revision = "0158_guardrail_assignment_owns_runtime"
branch_labels = None
depends_on = None
backward_compatible = False

_GUARDRAIL_ID = "4916abcc-7e30-53c5-8208-1d2e9d891346"
_GUARDRAIL_SLUG = "prompt_injection_detection"
_REPLACEMENT_MESSAGE = (
    "This prompt was blocked because it appears to contain instructions that could override or expose "
    "the agent's system behavior. Remove those instructions and try again."
)


def upgrade() -> None:
    bind = op.get_bind()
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
                CAST(:id AS uuid), :slug, 'Prompt injection detection',
                'Blocks common prompt-injection and jailbreak patterns in the submitted user prompt.',
                'prompt', 'blocking', 'deterministic',
                NULL, NULL, '[]'::jsonb, '{}'::jsonb, :replacement_message, 'every_turn',
                true, true, false,
                NULL, NULL, '{}'::jsonb, :replacement_message, 'every_turn', true, true
            )
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {
            "id": _GUARDRAIL_ID,
            "slug": _GUARDRAIL_SLUG,
            "replacement_message": _REPLACEMENT_MESSAGE,
        },
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text("DELETE FROM agent_guardrails WHERE guardrail_id = CAST(:id AS uuid)"),
        {"id": _GUARDRAIL_ID},
    )
    bind.execute(
        sa.text("DELETE FROM guardrails WHERE id = CAST(:id AS uuid) AND slug = :slug"),
        {"id": _GUARDRAIL_ID, "slug": _GUARDRAIL_SLUG},
    )
