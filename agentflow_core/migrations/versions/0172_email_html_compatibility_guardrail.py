"""Add the email HTML compatibility guardrail to every tenant catalog.

Revision ID: 0172_email_html_compatibility_guardrail
Revises: 0171_neutral_agent_prompt_defaults
Create Date: 2026-08-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0172_email_html_compatibility_guardrail"
down_revision = "0171_neutral_agent_prompt_defaults"
branch_labels = None
depends_on = None
backward_compatible = False

_GUARDRAIL_ID = "670bdf2e-fb1f-5c5c-a0dc-0abdfeeab62d"
_GUARDRAIL_SLUG = "email_html_compatibility"
_REPLACEMENT_MESSAGE = "The response could not satisfy the email HTML compatibility profile."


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
                CAST(:id AS uuid), :slug, 'Email HTML compatibility',
                'Requires the completed response to conform to email HTML compatibility profile v1.',
                'response', 'blocking', 'deterministic',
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
