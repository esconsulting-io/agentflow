"""Assign active system artifact types to MainAgent.

Fresh databases run Alembic before tenant bootstrap registers system agents.
The specialist assignments below are therefore best-effort during schema
migration; tenant bootstrap replays artifact default-agent grants after the
agent catalog exists.

Revision ID: 0092_assign_artifacts_to_main_agent
Revises: 0091_retire_legacy_model_panel_artifacts
Create Date: 2026-06-09
"""

from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.elements import TextClause

revision = "0092_assign_artifacts_to_main_agent"
down_revision = "0091_retire_legacy_model_panel_artifacts"
branch_labels = None
depends_on = None
backward_compatible = False

_SPECIALIST_ARTIFACT_ASSIGNMENTS = {
    "EmailsAgent": ("draft_email",),
    "MeetingsAgent": ("calendar", "draft_meeting_invite"),
    "RecordsAgent": ("records_table",),
    "SnowflakeAgent": ("warehouse_query_result",),
    "TasksAgent": ("tasks_table",),
}


logger = logging.getLogger(__name__)


def _statement_params(statement: TextClause) -> dict[str, object]:
    return {name: bind.value for name, bind in getattr(statement, "_bindparams", {}).items()}


def _execute_sql(statement: TextClause, *, action: str) -> int | None:
    sql_preview = " ".join(str(statement).split())
    params = _statement_params(statement)
    logger.info(f"Executing {revision}.{action}: sql={sql_preview} params={params}")
    result = op.get_bind().execute(statement)
    rowcount = getattr(result, "rowcount", None)
    logger.info(f"Completed {revision}.{action}: rowcount={rowcount}")
    return rowcount


def _artifact_names_bind(artifact_names: tuple[str, ...]):
    return sa.bindparam("artifact_names", list(artifact_names), type_=postgresql.ARRAY(sa.String()))


def upgrade() -> None:
    _assign_all_active_system_artifacts_to_main_agent()
    # Existing tenants already have specialist agents and receive these grants
    # here. Fresh tenants receive the same grants during post-migration
    # bootstrap, when the agent rows are first created.
    for agent_name, artifact_names in _SPECIALIST_ARTIFACT_ASSIGNMENTS.items():
        try:
            _assign_named_artifacts_to_agent(agent_name, artifact_names)
        except Exception:
            logger.exception(f"Failed to assign default artifacts to {agent_name}; rolling back {revision}")
            raise


def downgrade() -> None:
    _remove_all_active_system_artifacts_from_main_agent()
    for agent_name, artifact_names in _SPECIALIST_ARTIFACT_ASSIGNMENTS.items():
        _remove_named_artifacts_from_agent(agent_name, artifact_names)


def _assign_all_active_system_artifacts_to_main_agent() -> None:
    rowcount = _execute_sql(
        sa.text(
            """
            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, created_at, updated_at)
            SELECT main_agent.id, artifact_type.id, true, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            FROM agents main_agent
            CROSS JOIN artifacts artifact_type
            WHERE main_agent.name = 'MainAgent'
                AND main_agent.is_system_agent = true
                AND main_agent.is_active = true
                AND artifact_type.is_active = true
                AND artifact_type.created_by_user_id IS NULL
            ON CONFLICT (agent_id, artifact_id) DO UPDATE
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP;
            """
        ),
        action="assign_main_agent_artifacts",
    )
    if rowcount == 0:
        logger.warning(
            "MainAgent artifact backfill affected zero rows; this is expected on fresh databases before "
            "tenant bootstrap registers system agents, and bootstrap replays default artifact grants."
        )


def _assign_named_artifacts_to_agent(agent_name: str, artifact_names: tuple[str, ...]) -> None:
    rowcount = _execute_sql(
        sa.text(
            """
            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, created_at, updated_at)
            SELECT system_agent.id, artifact_type.id, true, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            FROM agents system_agent
            JOIN artifacts artifact_type
                ON artifact_type.name = ANY(:artifact_names)
            WHERE system_agent.name = :agent_name
                AND system_agent.is_system_agent = true
                AND system_agent.is_active = true
                AND artifact_type.is_active = true
                AND artifact_type.created_by_user_id IS NULL
            ON CONFLICT (agent_id, artifact_id) DO UPDATE
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP;
            """
        ).bindparams(
            _artifact_names_bind(artifact_names),
            agent_name=agent_name,
        ),
        action=f"assign_{agent_name}_artifacts",
    )
    if rowcount == 0:
        logger.warning(
            f"{agent_name} artifact backfill affected zero rows for {artifact_names}; this is expected on fresh "
            "databases before tenant bootstrap, but existing tenants should verify the system agent and artifact "
            "catalog rows exist."
        )


def _remove_all_active_system_artifacts_from_main_agent() -> None:
    _execute_sql(
        sa.text(
            """
            UPDATE agent_artifacts agent_artifact
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP
            FROM agents main_agent, artifacts artifact_type
            WHERE agent_artifact.agent_id = main_agent.id
                AND agent_artifact.artifact_id = artifact_type.id
                AND main_agent.name = 'MainAgent'
                AND main_agent.is_system_agent = true
                AND artifact_type.created_by_user_id IS NULL;
            """
        ),
        action="remove_main_agent_artifacts",
    )


def _remove_named_artifacts_from_agent(agent_name: str, artifact_names: tuple[str, ...]) -> None:
    _execute_sql(
        sa.text(
            """
            UPDATE agent_artifacts agent_artifact
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP
            FROM agents system_agent, artifacts artifact_type
            WHERE agent_artifact.agent_id = system_agent.id
                AND agent_artifact.artifact_id = artifact_type.id
                AND system_agent.name = :agent_name
                AND system_agent.is_system_agent = true
                AND artifact_type.name = ANY(:artifact_names)
                AND artifact_type.created_by_user_id IS NULL;
            """
        ).bindparams(
            _artifact_names_bind(artifact_names),
            agent_name=agent_name,
        ),
        action=f"remove_{agent_name}_artifacts",
    )
