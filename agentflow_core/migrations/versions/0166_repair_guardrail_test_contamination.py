"""Repair a guardrail-settings integration test write leaked into tenant data.

Revision ID: 0166_repair_guardrail_test_contamination
Revises: 0165_goal_turn_contract
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0166_repair_guardrail_test_contamination"
down_revision = "0165_goal_turn_contract"
branch_labels = None
depends_on = None
backward_compatible = False

_TEST_WRITER = "guardrail-settings-integration-test"
_TEST_POLICY = "Flag secrets and confidential identifiers."
_TEST_REPLACEMENT_MESSAGE = "Blocked for sensitive content."
_REPAIR_WRITER = "system:repair-guardrail-test-contamination"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            UPDATE guardrails
            SET policy = default_policy,
                model = default_model,
                config = default_config,
                replacement_message = default_replacement_message,
                cadence = default_cadence,
                is_custom = false,
                updated_by_user_id = :repair_writer,
                updated_at = CURRENT_TIMESTAMP
            WHERE slug = 'pii_detection'
              AND updated_by_user_id = :test_writer
              AND policy = :test_policy
              AND replacement_message = :test_replacement_message
              AND model IS NOT DISTINCT FROM default_model
              AND config IS NOT DISTINCT FROM default_config
              AND cadence IS NOT DISTINCT FROM default_cadence
              AND is_custom = true
            """
        ),
        {
            "test_writer": _TEST_WRITER,
            "test_policy": _TEST_POLICY,
            "test_replacement_message": _TEST_REPLACEMENT_MESSAGE,
            "repair_writer": _REPAIR_WRITER,
        },
    )


def downgrade() -> None:
    # This is a one-way data repair. Reintroducing known test contamination on
    # downgrade would be unsafe and would overwrite any later tenant changes.
    return None
