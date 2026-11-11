"""Retire legacy automation artifact catalog rows.

Revision ID: 0093_retire_legacy_automation_artifacts
Revises: 0092_assign_artifacts_to_main_agent
Create Date: 2026-06-09
"""

from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.elements import TextClause

revision = "0093_retire_legacy_automation_artifacts"
down_revision = "0092_assign_artifacts_to_main_agent"
branch_labels = None
depends_on = None
backward_compatible = False

_LEGACY_AUTOMATION_ARTIFACTS = ("draft_agent_automation", "draft_scheduled_task")


logger = logging.getLogger(__name__)


def _statement_params(statement: TextClause) -> dict[str, object]:
    return {name: bind.value for name, bind in getattr(statement, "_bindparams", {}).items()}


def _execute_sql(statement: TextClause, *, action: str) -> None:
    sql_preview = " ".join(str(statement).split())
    params = _statement_params(statement)
    logger.info(f"Executing {revision}.{action}: sql={sql_preview} params={params}")
    result = op.get_bind().execute(statement)
    logger.info(f"Completed {revision}.{action}: rowcount={getattr(result, 'rowcount', None)}")


def upgrade() -> None:
    _execute_sql(
        sa.text(
            """
            WITH retired_artifacts AS (
                UPDATE artifacts
                SET is_active = false,
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ANY(:artifact_names)
                    AND created_by_user_id IS NULL
                RETURNING id
            )
            UPDATE agent_artifacts
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_id IN (SELECT id FROM retired_artifacts);
            """
        ).bindparams(
            sa.bindparam(
                "artifact_names",
                list(_LEGACY_AUTOMATION_ARTIFACTS),
                type_=postgresql.ARRAY(sa.String()),
            )
        ),
        action="retire_legacy_automation_artifacts",
    )


def downgrade() -> None:
    _execute_sql(
        sa.text(
            """
            WITH restored_artifacts AS (
                UPDATE artifacts
                SET is_active = true,
                    updated_at = CURRENT_TIMESTAMP
                WHERE name = ANY(:artifact_names)
                    AND created_by_user_id IS NULL
                RETURNING id
            )
            UPDATE agent_artifacts
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_id IN (SELECT id FROM restored_artifacts);
            """
        ).bindparams(
            sa.bindparam(
                "artifact_names",
                list(_LEGACY_AUTOMATION_ARTIFACTS),
                type_=postgresql.ARRAY(sa.String()),
            )
        ),
        action="restore_legacy_automation_artifacts",
    )
