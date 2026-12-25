"""Tenant-scoped writes to guardrail assignments and their settings."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_configuration_errors import AgentConfigurationConflict
from agentflow_core.catalog.assignment import AssignmentSource
from agentflow_core.database.agent_assignment_store import _AGENT_GUARDRAIL_INSTANCE_COLUMNS, GuardrailInstanceRow
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class GuardrailAssignmentStore:
    db: PostgreSQLSessionPool

    async def validate_guardrail_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_ids: list[str],
    ) -> None:
        """Validate selected guardrails while locking their catalog rows.

        The request-level validation can race an availability change. The
        write transaction is the authority for whether a new assignment is
        still allowed; an existing active instance remains assignable when the
        guardrail is unavailable.
        """
        if not guardrail_ids:
            return
        result = await session.execute(
            text(
                """
                SELECT g.id::text AS id, g.available,
                       EXISTS (
                           SELECT 1
                           FROM agent_guardrails existing
                           WHERE existing.agent_id = :agent_id
                             AND existing.guardrail_id = g.id
                             AND existing.archived_at IS NULL
                       ) AS already_assigned
                FROM guardrails g
                WHERE g.id = ANY(CAST(:guardrail_ids AS uuid[]))
                  AND g.archived_at IS NULL
                FOR UPDATE OF g
                """
            ),
            {"agent_id": agent_id, "guardrail_ids": guardrail_ids},
        )
        rows = {row.id: row for row in result.fetchall()}
        missing = [guardrail_id for guardrail_id in guardrail_ids if guardrail_id not in rows]
        if missing:
            raise AgentConfigurationConflict(f"Guardrail ids not found or inactive: {', '.join(missing)}")
        unavailable = [
            guardrail_id
            for guardrail_id in guardrail_ids
            if not rows[guardrail_id].available and not rows[guardrail_id].already_assigned
        ]
        if unavailable:
            raise AgentConfigurationConflict(
                "Guardrail ids unavailable and not already assigned: " + ", ".join(unavailable)
            )

    async def assign_guardrails_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_ids: list[str],
        *,
        assigned_by: str,
    ) -> None:
        """Give a new agent an instance of each listed catalog guardrail, snapshotted from its current settings.

        Runs in the caller's ``session`` without committing, so agent creation and its guardrail instances commit
        together.
        """
        if not guardrail_ids:
            return
        await session.execute(
            text(
                """
                INSERT INTO agent_guardrails (
                    agent_id, guardrail_id, instance_id, policy, model,
                    config, replacement_message, cadence, check_every_n_messages, on_violation,
                    assignment_source, created_by_user_id, updated_by_user_id
                )
                SELECT
                    CAST(:agent_id AS varchar(255)), g.id, gen_random_uuid(), g.policy, g.model,
                    g.config, g.replacement_message, g.cadence, g.check_every_n_messages, g.on_violation,
                    :assignment_source, :assigned_by, :assigned_by
                FROM guardrails g
                WHERE g.id = ANY(CAST(:guardrail_ids AS uuid[])) AND g.archived_at IS NULL
                FOR SHARE OF g
                ON CONFLICT (agent_id, guardrail_id) DO NOTHING
                """
            ),
            {
                "agent_id": agent_id,
                "guardrail_ids": sorted(set(guardrail_ids)),
                "assignment_source": AssignmentSource.USER.value,
                "assigned_by": assigned_by,
            },
        )

    async def assign_guardrail_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_id: str,
        *,
        assigned_by: str,
    ) -> bool:
        """Activate a guardrail assignment in the caller's transaction; return whether a row was written.

        Assigning a guardrail the agent does not hold snapshots the current catalog settings, whether no instance
        exists or an inactive one does. Assigning one the agent already holds keeps that instance's settings. An
        unavailable guardrail is assignable only to an agent that already holds it, and an archived one never is:
        the catalog row is share-locked, so an assignment waits for a concurrent delete and then writes nothing.
        """
        result = await session.execute(
            text(
                """
                INSERT INTO agent_guardrails (
                    agent_id, guardrail_id, instance_id, policy, model,
                    config, replacement_message, cadence, check_every_n_messages, on_violation,
                    assignment_source, created_by_user_id, updated_by_user_id
                )
                SELECT
                    CAST(:agent_id AS varchar(255)), g.id, gen_random_uuid(), g.policy, g.model,
                    g.config, g.replacement_message, g.cadence, g.check_every_n_messages, g.on_violation,
                    CAST(:assignment_source AS varchar(32)),
                    CAST(:assigned_by AS varchar(255)), CAST(:assigned_by AS varchar(255))
                FROM guardrails g
                WHERE g.id = CAST(:guardrail_id AS uuid)
                  AND g.archived_at IS NULL
                  AND (
                      g.available = true
                      OR EXISTS (
                          SELECT 1
                          FROM agent_guardrails existing
                          WHERE existing.agent_id = CAST(:agent_id AS varchar(255))
                            AND existing.guardrail_id = g.id
                            AND existing.archived_at IS NULL
                      )
                  )
                FOR SHARE OF g
                ON CONFLICT (agent_id, guardrail_id) DO UPDATE SET
                    policy = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.policy ELSE EXCLUDED.policy END,
                    model = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.model ELSE EXCLUDED.model END,
                    config = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.config ELSE EXCLUDED.config END,
                    replacement_message = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.replacement_message ELSE EXCLUDED.replacement_message END,
                    cadence = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.cadence ELSE EXCLUDED.cadence END,
                    check_every_n_messages = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.check_every_n_messages ELSE EXCLUDED.check_every_n_messages END,
                    on_violation = CASE WHEN agent_guardrails.archived_at IS NULL
                        THEN agent_guardrails.on_violation
                        ELSE EXCLUDED.on_violation END,
                    archived_at = NULL,
                    assignment_source = EXCLUDED.assignment_source,
                    updated_by_user_id = EXCLUDED.updated_by_user_id,
                    updated_at = CURRENT_TIMESTAMP
                """
            ),
            {
                "agent_id": agent_id,
                "guardrail_id": guardrail_id,
                "assignment_source": AssignmentSource.USER.value,
                "assigned_by": assigned_by,
            },
        )
        return cast(CursorResult[Any], result).rowcount > 0  # stubs type DML execute() as Result

    async def unassign_guardrail(
        self, agent_id: str, guardrail_slug: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Archive (remove) a live guardrail instance; return whether one was archived.

        Requires a live instance (``archived_at IS NULL``) so detaching an already-removed or never-assigned guardrail
        returns ``False`` and leaves the row untouched; removal archives the row, so re-assigning restores it.
        """
        try:
            async with write_scope(self.db, session) as session:
                result = await session.execute(
                    text(
                        """
                        UPDATE agent_guardrails AS a
                        SET archived_at = CURRENT_TIMESTAMP, assignment_source = :assignment_source,
                            updated_at = CURRENT_TIMESTAMP
                        FROM guardrails AS g
                        WHERE g.id = a.guardrail_id AND g.slug = :guardrail_slug AND g.archived_at IS NULL
                          AND a.agent_id = :agent_id AND a.archived_at IS NULL
                        """
                    ),
                    {
                        "agent_id": agent_id,
                        "guardrail_slug": guardrail_slug,
                        "assignment_source": AssignmentSource.USER.value,
                    },
                )
                # AsyncSession.execute erases CursorResult for non-returning DML.
                return cast(CursorResult[Any], result).rowcount > 0
        except SQLAlchemyError as e:
            e.add_note(f"Failed to unassign guardrail {guardrail_slug!r} from agent {agent_id}")
            raise

    async def update_agent_guardrail_instance_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_slug: str,
        *,
        policy: str | None,
        model: str | None,
        config: dict[str, object],
        replacement_message: str,
        cadence: str,
        check_every_n_messages: int,
        on_violation: str,
        updated_by: str,
    ) -> GuardrailInstanceRow | None:
        """Update the editable settings of an active agent-owned instance in the caller's transaction."""
        result = await session.execute(
            text(
                f"""
                UPDATE agent_guardrails AS a
                SET policy = CAST(:policy AS text),
                    model = CAST(:model AS text),
                    config = CAST(:config AS jsonb),
                    replacement_message = CAST(:replacement_message AS text),
                    cadence = CAST(:cadence AS text),
                    check_every_n_messages = :check_every_n_messages,
                    on_violation = :on_violation,
                    updated_by_user_id = :updated_by,
                    updated_at = CURRENT_TIMESTAMP
                FROM guardrails AS g
                WHERE g.id = a.guardrail_id AND g.slug = :guardrail_slug AND g.archived_at IS NULL
                  AND a.agent_id = :agent_id AND a.archived_at IS NULL
                RETURNING {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                """  # noqa: S608  # QRY-5[module-constant]: _AGENT_GUARDRAIL_INSTANCE_COLUMNS module constant
            ),
            {
                "agent_id": agent_id,
                "guardrail_slug": guardrail_slug,
                "policy": policy,
                "model": model,
                "config": json.dumps(config),
                "replacement_message": replacement_message,
                "cadence": cadence,
                "check_every_n_messages": check_every_n_messages,
                "on_violation": on_violation,
                "updated_by": updated_by,
            },
        )
        row = result.fetchone()
        return cast(GuardrailInstanceRow, dict(row._mapping)) if row else None
