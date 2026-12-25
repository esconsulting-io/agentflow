"""Assign catalog resources to agents and keep required tools in sync."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_tool_requirements import (
    RequiredToolError,
    get_agent_tool_requirements,
    require_resource_not_included,
    sync_agent_tool_requirements,
)
from agentflow_core.catalog.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    lock_catalog_resource_assignments,
    require_private_tools_stay_with_their_creator,
    validate_tool_assignment_ids,
)
from agentflow_core.catalog.assignment import (
    ASSIGNMENT_OVERRIDE_KEYS,
    AssignmentSource,
)
from agentflow_core.database.agent_assignment_store import (
    _assignment_identifiers,
    lock_active_agents_in_session,
)
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key, tool_lock_key
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.runtime_resources.dependencies import tool_companions
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ResourceAssignments:
    db: PostgreSQLSessionPool

    async def assign_tool_to_agent(
        self,
        agent_id: str,
        tool_id: str,
        overrides: dict[str, object] | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Persist a user-owned assignment of an available tool.

        ``overrides`` replaces the agent's approval and execution-timeout overrides (``ASSIGNMENT_OVERRIDE_KEYS``;
        an omitted key clears that override); ``None`` keeps the assignment's existing overrides.

        Acquires the same transaction-scoped advisory lock that
        ``ToolService.archive_tool`` uses. Without it, a concurrent
        unregister could pass its `count_active_assignments == 0` check
        between this insert and its cascade `UPDATE agent_tools`,
        silently wiping the row this insert just created.
        """

        try:
            async with write_scope(self.db, session) as session:
                return await self._assign_tool_to_agent_in_session(session, agent_id, tool_id, overrides)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to assign tool '{tool_id}' to agent {agent_id}")
            raise

    async def _assign_tool_to_agent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        tool_id: str,
        overrides: dict[str, object] | None,
    ) -> bool:
        await self.assign_tool_to_agents([agent_id], tool_id, overrides=overrides, session=session)
        return True

    async def assign_tool_to_agents(
        self,
        agent_ids: list[str],
        tool_id: str,
        *,
        session: AsyncSession,
        overrides: dict[str, object] | None = None,
    ) -> None:
        """Assign one tool to an exact set of agents in the caller's transaction."""
        if not agent_ids:
            return
        if len(agent_ids) != len(set(agent_ids)):
            raise ValueError("Tool assignments cannot contain duplicate agent ids")
        if overrides is not None and not set(overrides) <= ASSIGNMENT_OVERRIDE_KEYS:
            raise ValueError(
                f"Unsupported tool assignment overrides: {sorted(set(overrides) - ASSIGNMENT_OVERRIDE_KEYS)}"
            )
        await lock_catalog_resource_assignments(session, tool_ids=[tool_id])
        await acquire_locks(session, [*(agent_lock_key(agent_id) for agent_id in agent_ids), tool_lock_key(tool_id)])
        await require_private_tools_stay_with_their_creator(session, [(agent_id, tool_id) for agent_id in agent_ids])
        result = await session.execute(
            text("""
                INSERT INTO agent_tools (
                    agent_id, tool_id, config, assignment_source
                )
                SELECT
                    a.id,
                    t.id,
                    COALESCE(CAST(:overrides AS jsonb), '{}'::jsonb),
                    :assignment_source
                FROM agents a
                JOIN tools t ON t.id = CAST(:tool_id AS uuid) AND (t.available = true AND t.archived_at IS NULL)
                WHERE a.id = ANY(CAST(:agent_ids AS text[])) AND a.archived_at IS NULL
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    config = (COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason'
                              - '_managed_by_tool_requirement' - '_user_disabled_before_requirement'
                              - CASE WHEN CAST(:overrides AS jsonb) IS NULL THEN ARRAY[]::text[]
                                     ELSE CAST(:override_keys AS text[]) END)
                             || COALESCE(CAST(:overrides AS jsonb), '{}'::jsonb),
                    archived_at = NULL,
                    assignment_source = :assignment_source,
                    updated_at = CURRENT_TIMESTAMP
                RETURNING (
                    SELECT t.source = 'mcp_server' OR t.name = ANY(CAST(:companion_owners AS text[]))
                    FROM tools t WHERE t.id = agent_tools.tool_id
                ) AS affects_requirements
            """),
            {
                "agent_ids": agent_ids,
                "tool_id": tool_id,
                "overrides": None if overrides is None else json.dumps(overrides),
                "override_keys": sorted(ASSIGNMENT_OVERRIDE_KEYS),
                "assignment_source": AssignmentSource.USER.value,
                "companion_owners": list(tool_companions()),
            },
        )
        assignments = result.scalars().all()
        if len(assignments) != len(agent_ids):
            raise ValueError(f"Cannot assign tool '{tool_id}': available tool or agent not found")
        if any(assignments):
            await sync_agent_tool_requirements(self.db, agent_ids=agent_ids, session=session)

    async def unassign_tool_from_agent(
        self, agent_id: str, tool_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Persist a user-owned removed (archived) tool assignment; the row stays."""
        try:
            async with write_scope(self.db, session) as session:
                await acquire_locks(
                    session,
                    [agent_lock_key(agent_id), tool_lock_key(tool_id)],
                )
                requirements = (await get_agent_tool_requirements(session, [agent_id]))[agent_id]
                for requirement in requirements.values():
                    if requirement.tool_id == tool_id:
                        raise RequiredToolError(
                            f"Tool '{requirement.name}' is required for {', '.join(requirement.reasons)}"
                        )
                result = await session.execute(
                    text("""
                        INSERT INTO agent_tools (
                            agent_id, tool_id, config, archived_at, assignment_source
                        )
                        SELECT
                            a.id,
                            t.id,
                            '{}'::jsonb,
                            CURRENT_TIMESTAMP,
                            :assignment_source
                        FROM agents a
                        JOIN tools t ON t.id = CAST(:tool_id AS uuid)
                        WHERE a.id = :agent_id AND a.archived_at IS NULL
                        ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                            config = COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason',
                            archived_at = COALESCE(agent_tools.archived_at, CURRENT_TIMESTAMP),
                            assignment_source = :assignment_source,
                            updated_at = CURRENT_TIMESTAMP
                        RETURNING tool_id
                    """),
                    {
                        "agent_id": agent_id,
                        "tool_id": tool_id,
                        "assignment_source": AssignmentSource.USER.value,
                    },
                )
                if result.scalar_one_or_none() is None:
                    raise ValueError(
                        f"Cannot unassign tool '{tool_id}' from agent '{agent_id}': tool or active agent not found"
                    )
                await sync_agent_tool_requirements(self.db, agent_ids=[agent_id], session=session)
                logger.debug(f"Unassigned tool '{tool_id}' from agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to unassign tool '{tool_id}' from agent {agent_id}")
            raise

    async def _replace_agent_tool_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        tool_ids: list[str],
    ) -> None:
        desired_ids = validate_tool_assignment_ids(tool_ids)
        await lock_catalog_resource_assignments(session, tool_ids=desired_ids)
        await acquire_locks(
            session,
            [agent_lock_key(agent_id), *(tool_lock_key(tool_id) for tool_id in sorted(desired_ids))],
        )
        if desired_ids:
            # A tool id is acceptable when it is an active catalog tool or when the
            # agent already carries an assignment row for it. The latter keeps an
            # assigned-but-catalog-disabled tool surviving an exact-snapshot save
            # (hydrate -> save round-trip) instead of hard-failing; genuinely
            # unknown or never-assigned inactive ids still fail loudly.
            existing_result = await session.execute(
                text("""
                    SELECT t.id::text FROM tools t
                    WHERE t.id = ANY(CAST(:tool_ids AS uuid[]))
                      AND (
                          (t.available = true AND t.archived_at IS NULL)
                          OR EXISTS (
                              SELECT 1 FROM agent_tools at
                              WHERE at.agent_id = :agent_id AND at.tool_id = t.id
                          )
                      )
                """),
                {"tool_ids": desired_ids, "agent_id": agent_id},
            )
            existing_ids = set(existing_result.scalars().all())
            missing_ids = [tool_id for tool_id in desired_ids if tool_id not in existing_ids]
            if missing_ids:
                raise InvalidToolAssignmentsError(f"Tool ids not found or inactive: {', '.join(missing_ids)}")
            await require_private_tools_stay_with_their_creator(
                session, [(agent_id, tool_id) for tool_id in desired_ids]
            )

        agent_result = await session.execute(
            text("SELECT id FROM agents WHERE id = :agent_id AND archived_at IS NULL"),
            {"agent_id": agent_id},
        )
        if agent_result.scalar_one_or_none() is None:
            raise ValueError(f"Active agent '{agent_id}' not found")

        requirements = (await get_agent_tool_requirements(session, [agent_id]))[agent_id]
        # Existing managed grants keep their lifecycle when an editor echoes the
        # effective catalog. Newly submitted tool roots remain independent even
        # when a skill/artifact selected in this same save also requires them.
        await session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, archived_at, assignment_source)
                SELECT CAST(:agent_id AS text), t.id, '{}'::jsonb,
                       CASE WHEN t.id = ANY(CAST(:tool_ids AS uuid[])) THEN NULL ELSE CURRENT_TIMESTAMP END, 'user'
                FROM tools t
                WHERE ((t.available = true AND t.archived_at IS NULL) OR EXISTS (
                    SELECT 1 FROM agent_tools old
                    WHERE old.agent_id = CAST(:agent_id AS text) AND old.tool_id = t.id
                ))
                  AND (t.name <> ALL(CAST(:required_names AS text[]))
                       OR t.id = ANY(CAST(:tool_ids AS uuid[])))
                  AND NOT EXISTS (
                      SELECT 1 FROM agent_tools managed
                      WHERE managed.agent_id = CAST(:agent_id AS text) AND managed.tool_id = t.id
                        AND managed.assignment_source = 'system_default'
                        AND (managed.config->>'_managed_by_tool_requirement' = 'true'
                             OR managed.config->>'_managed_by_kb_capability' = 'true')
                  )
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    archived_at = CASE WHEN EXCLUDED.archived_at IS NULL THEN NULL
                                       ELSE COALESCE(agent_tools.archived_at, EXCLUDED.archived_at) END,
                    config = agent_tools.config - 'disabled_reason',
                    assignment_source = 'user',
                    updated_at = CURRENT_TIMESTAMP
            """),
            {
                "agent_id": agent_id,
                "tool_ids": desired_ids,
                "required_names": list(requirements),
            },
        )
        await sync_agent_tool_requirements(self.db, agent_ids=[agent_id], session=session)

    async def assign_knowledge_base(
        self, agent_id: str, knowledge_base_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        return await self._assign_resource(
            "agent_knowledge_bases", "knowledge_base_id", [agent_id], knowledge_base_id, session=session
        )

    async def unassign_knowledge_base(
        self, agent_id: str, knowledge_base_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        return await self._unassign_resource(
            "agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id, session=session
        )

    async def assign_skill(self, agent_id: str, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._assign_resource(
            "agent_skills",
            "skill_id",
            [agent_id],
            skill_id,
            assignment_source=AssignmentSource.USER.value,
            session=session,
        )

    async def assign_skill_to_agents(self, agent_ids: list[str], skill_id: str, *, session: AsyncSession) -> None:
        """Attach an explicit skill selection and converge all selected agents together."""
        if not agent_ids:
            return
        await lock_active_agents_in_session(session, agent_ids)
        await self._assign_resource(
            "agent_skills",
            "skill_id",
            agent_ids,
            skill_id,
            assignment_source=AssignmentSource.USER.value,
            session=session,
        )

    async def assign_default_resources_if_absent(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
        session: AsyncSession | None = None,
    ) -> tuple[int, int]:
        """Seed skill and artifact defaults with bounded session and query use."""
        if not skill_assignments and not artifact_assignments:
            return 0, 0

        async with write_scope(self.db, session) as session:
            await lock_catalog_resource_assignments(
                session,
                skill_ids=[resource_id for _, resource_id in skill_assignments],
                artifact_ids=[resource_id for _, resource_id in artifact_assignments],
            )
            await acquire_locks(
                session,
                [agent_lock_key(agent_id) for agent_id, _ in (*skill_assignments, *artifact_assignments)],
            )
            inserted_skills = 0
            inserted_artifacts = 0
            if skill_assignments:
                result = await session.execute(
                    text(
                        "INSERT INTO agent_skills (agent_id, skill_id, assignment_source) "
                        "SELECT CAST(binding.agent_id AS uuid), CAST(binding.resource_id AS uuid), 'system_default' "
                        "FROM jsonb_to_recordset(CAST(:bindings AS jsonb)) "
                        "AS binding(agent_id text, resource_id text) "
                        "ON CONFLICT (agent_id, skill_id) DO NOTHING "
                        "RETURNING 1"
                    ),
                    {
                        "bindings": json.dumps(
                            [
                                {"agent_id": agent_id, "resource_id": resource_id}
                                for agent_id, resource_id in skill_assignments
                            ],
                            separators=(",", ":"),
                        )
                    },
                )
                inserted_skills = len(result.all())

            if artifact_assignments:
                result = await session.execute(
                    text(
                        "INSERT INTO agent_artifacts (agent_id, artifact_id, assignment_source) "
                        "SELECT binding.agent_id, CAST(binding.resource_id AS uuid), :assignment_source "
                        "FROM jsonb_to_recordset(CAST(:bindings AS jsonb)) "
                        "AS binding(agent_id text, resource_id text) "
                        "ON CONFLICT (agent_id, artifact_id) DO NOTHING "
                        "RETURNING 1"
                    ),
                    {
                        "bindings": json.dumps(
                            [
                                {"agent_id": agent_id, "resource_id": resource_id}
                                for agent_id, resource_id in artifact_assignments
                            ],
                            separators=(",", ":"),
                        ),
                        "assignment_source": AssignmentSource.SYSTEM_DEFAULT.value,
                    },
                )
                inserted_artifacts = len(result.all())

            return inserted_skills, inserted_artifacts

    async def unassign_skill(self, agent_id: str, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._unassign_resource(
            "agent_skills",
            "skill_id",
            agent_id,
            skill_id,
            assignment_source=AssignmentSource.USER.value,
            session=session,
        )

    async def assign_artifact(self, agent_id: str, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._assign_resource(
            "agent_artifacts",
            "artifact_id",
            [agent_id],
            artifact_id,
            assignment_source=AssignmentSource.USER.value,
            session=session,
        )

    async def unassign_artifact(self, agent_id: str, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._unassign_resource(
            "agent_artifacts",
            "artifact_id",
            agent_id,
            artifact_id,
            assignment_source=AssignmentSource.USER.value,
            session=session,
        )

    async def _assign_resource(
        self,
        table: str,
        resource_col: str,
        agent_ids: list[str],
        resource_id: str,
        *,
        assignment_source: str | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        table, resource_col = _assignment_identifiers(table, resource_col)
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        source_update = ", assignment_source = EXCLUDED.assignment_source" if assignment_source is not None else ""
        try:
            async with write_scope(self.db, session) as session:
                await lock_catalog_resource_assignments(
                    session,
                    knowledge_base_ids=[resource_id] if table == "agent_knowledge_bases" else None,
                    skill_ids=[resource_id] if table == "agent_skills" else None,
                    artifact_ids=[resource_id] if table == "agent_artifacts" else None,
                )
                await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
                await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}{source_column}) "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        f"SELECT agent_id, CAST(:resource_id AS uuid){source_value} "
                        "FROM unnest(CAST(:agent_ids AS text[])) AS agent_id "
                        f"ON CONFLICT (agent_id, {resource_col}) DO UPDATE SET "
                        f"archived_at = NULL{source_update}, updated_at = CURRENT_TIMESTAMP"
                    ),
                    {
                        "agent_ids": agent_ids,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                await sync_agent_tool_requirements(self.db, agent_ids=agent_ids, session=session)
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to assign {resource_col}={resource_id!r} to {len(agent_ids)} agent(s)")
            raise

    async def _unassign_resource(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
        *,
        assignment_source: str | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        table, resource_col = _assignment_identifiers(table, resource_col)
        source_update = ", assignment_source = :assignment_source" if assignment_source is not None else ""
        try:
            async with write_scope(self.db, session) as session:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                if table in {"agent_skills", "agent_artifacts"}:
                    catalog_table = "skills" if table == "agent_skills" else "artifacts"
                    name = await session.scalar(
                        text(f"SELECT name FROM {catalog_table} WHERE id = CAST(:resource_id AS uuid)"),  # noqa: S608  # QRY-5[fixed-identifier]: catalog_table is one of two literals
                        {"resource_id": resource_id},
                    )
                    if name is not None:
                        await require_resource_not_included(
                            session, agent_id, "skill" if table == "agent_skills" else "artifact", name
                        )
                result = await session.execute(
                    text(
                        f"UPDATE {table} SET archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP){source_update}, "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        "updated_at = CURRENT_TIMESTAMP "
                        f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                    ),
                    {
                        "agent_id": agent_id,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                await sync_agent_tool_requirements(self.db, agent_ids=[agent_id], session=session)
                return cast(CursorResult[Any], result).rowcount > 0  # stubs type DML execute() as Result
        except SQLAlchemyError as e:
            e.add_note(f"Failed to unassign {resource_col}={resource_id!r} from agent {agent_id}")
            raise
