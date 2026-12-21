"""Replace the legacy five-minute approval timeout with no timeout.

Revision ID: 0156_default_approvals_never_expire
Revises: 0155_generalized_guardrails
Create Date: 2026-07-23
"""

from __future__ import annotations

from alembic import op

revision = "0156_default_approvals_never_expire"
down_revision = "0155_generalized_guardrails"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # The old default was persisted as 300, so a stored 300 cannot be
    # distinguished from an operator selecting the same value. Preserve every
    # non-default timeout and move the materialized default to JSON null.
    op.execute(
        """
        UPDATE tools
        SET configuration = CASE
                WHEN configuration #> '{approval_config,timeout_seconds}' = '300'::jsonb
                THEN jsonb_set(
                    jsonb_set(
                        configuration,
                        '{approval_timeout}',
                        'null'::jsonb,
                        false
                    ),
                    '{approval_config,timeout_seconds}',
                    'null'::jsonb,
                    false
                )
                ELSE jsonb_set(
                    configuration,
                    '{approval_timeout}',
                    'null'::jsonb,
                    false
                )
            END,
            updated_at = CURRENT_TIMESTAMP
        WHERE configuration->'approval_timeout' = '300'::jsonb
        """
    )
    op.execute(
        """
        UPDATE agent_tools
        SET config = jsonb_set(
                config,
                '{approval_timeout}',
                'null'::jsonb,
                false
            ),
            updated_at = CURRENT_TIMESTAMP
        WHERE config->'approval_timeout' = '300'::jsonb
        """
    )
    # Approval artifacts predate the exact persisted-request decoder. Backfill
    # its required lifecycle field and remove the never-populated session field
    # before the stricter runtime starts reading them.
    op.execute(
        """
        UPDATE artifact_instances
        SET content = content - 'session_id',
            state = CASE
                WHEN state ? 'escalated' THEN state
                ELSE jsonb_set(state, '{escalated}', 'false'::jsonb, true)
            END,
            updated_at = CURRENT_TIMESTAMP
        WHERE artifact_type = 'approval_request'
          AND (
              content ? 'session_id'
              OR NOT (state ? 'escalated')
          )
        """
    )


def downgrade() -> None:
    # The previous runtime already interpreted JSON null as its five-minute
    # default, so no lossy reconstruction is required.
    pass
