"""Make per-agent assignment the guardrail runtime control.

Revision ID: 0158_guardrail_assignment_owns_runtime
Revises: 0157_drop_conversation_marker_severity
Create Date: 2026-07-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0158_guardrail_assignment_owns_runtime"
down_revision = "0157_drop_conversation_marker_severity"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "guardrail_runtime_catalog_backfill",
        sa.Column(
            "guardrail_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("default_enabled", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "guardrail_assignment_runtime_backfill",
        sa.Column("agent_id", sa.String(255), primary_key=True),
        sa.Column(
            "guardrail_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "deactivated_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
    )
    op.execute(
        """
        INSERT INTO guardrail_runtime_catalog_backfill
            (guardrail_id, enabled, default_enabled)
        SELECT id, enabled, default_enabled
        FROM guardrails
        WHERE enabled = false OR default_enabled = false
        """
    )
    op.execute(
        """
        INSERT INTO guardrail_assignment_runtime_backfill
            (agent_id, guardrail_id, deactivated_at)
        SELECT assignment.agent_id, assignment.guardrail_id, CURRENT_TIMESTAMP
        FROM agent_guardrails AS assignment
        JOIN guardrails AS guardrail ON guardrail.id = assignment.guardrail_id
        WHERE assignment.is_active = true
          AND guardrail.enabled = false
        """
    )
    op.execute(
        """
        UPDATE agent_guardrails AS assignment
        SET is_active = false, updated_at = migrated.deactivated_at
        FROM guardrail_assignment_runtime_backfill AS migrated
        WHERE assignment.agent_id = migrated.agent_id
          AND assignment.guardrail_id = migrated.guardrail_id
        """
    )
    op.execute(
        """
        UPDATE guardrails AS guardrail
        SET is_custom = recalculated.is_custom,
            updated_at = CURRENT_TIMESTAMP
        FROM (
            SELECT id, (
                    policy IS DISTINCT FROM default_policy
                    OR model IS DISTINCT FROM default_model
                    OR replacement_message IS DISTINCT FROM default_replacement_message
                    OR config IS DISTINCT FROM default_config
                    OR cadence IS DISTINCT FROM default_cadence
                ) AS is_custom
            FROM guardrails
        ) AS recalculated
        WHERE guardrail.id = recalculated.id
          AND guardrail.is_custom IS DISTINCT FROM recalculated.is_custom
        """
    )
    op.execute(
        """
        UPDATE guardrails
        SET enabled = true, default_enabled = true
        WHERE enabled = false OR default_enabled = false
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE guardrails AS guardrail
        SET enabled = CASE
                WHEN EXISTS (
                    SELECT 1
                    FROM agent_guardrails AS current_assignment
                    WHERE current_assignment.guardrail_id = guardrail.id
                      AND current_assignment.is_active = true
                )
                THEN true
                ELSE migrated.enabled
            END,
            default_enabled = migrated.default_enabled,
            is_custom = (
                guardrail.policy IS DISTINCT FROM guardrail.default_policy
                OR guardrail.model IS DISTINCT FROM guardrail.default_model
                OR guardrail.replacement_message IS DISTINCT FROM guardrail.default_replacement_message
                OR guardrail.config IS DISTINCT FROM guardrail.default_config
                OR guardrail.cadence IS DISTINCT FROM guardrail.default_cadence
                OR CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM agent_guardrails AS current_assignment
                        WHERE current_assignment.guardrail_id = guardrail.id
                          AND current_assignment.is_active = true
                    )
                    THEN true
                    ELSE migrated.enabled
                END IS DISTINCT FROM migrated.default_enabled
            ),
            updated_at = CURRENT_TIMESTAMP
        FROM guardrail_runtime_catalog_backfill AS migrated
        WHERE guardrail.id = migrated.guardrail_id
        """
    )
    op.execute(
        """
        UPDATE agent_guardrails AS assignment
        SET is_active = true, updated_at = CURRENT_TIMESTAMP
        FROM guardrail_assignment_runtime_backfill AS migrated
        WHERE assignment.agent_id = migrated.agent_id
          AND assignment.guardrail_id = migrated.guardrail_id
          AND assignment.is_active = false
          AND assignment.updated_at = migrated.deactivated_at
          AND NOT EXISTS (
              SELECT 1
              FROM agent_guardrails AS current_assignment
              WHERE current_assignment.guardrail_id = migrated.guardrail_id
                AND current_assignment.is_active = true
          )
        """
    )
    op.drop_table("guardrail_assignment_runtime_backfill")
    op.drop_table("guardrail_runtime_catalog_backfill")
