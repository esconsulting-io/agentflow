"""Read agent assignments and reverse lookups within the caller's tenant session."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict, cast
import uuid

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import AgentRef
from agentflow_core.database.errors import AgentsNotFoundError
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

# Instance rows always join their catalog row (alias g) for the slug; the instance (alias a) holds only the
# editable settings plus identity and audit columns.
_AGENT_GUARDRAIL_INSTANCE_COLUMNS = """
a.instance_id, a.guardrail_id::text AS guardrail_id, g.slug, a.policy, a.model,
a.config, a.replacement_message, a.cadence, a.check_every_n_messages, a.on_violation,
(a.archived_at IS NULL) AS is_active,
a.assignment_source, a.created_by_user_id, a.updated_by_user_id, a.created_at, a.updated_at
"""

# Assignment table and resource column names are interpolated into SQL, so only these exact pairs are accepted.
_ASSIGNMENT_RESOURCE_COLUMNS: dict[str, str] = {
    "agent_knowledge_bases": "knowledge_base_id",
    "agent_skills": "skill_id",
    "agent_artifacts": "artifact_id",
    "agent_tools": "tool_id",
}


def _assignment_identifiers(table: str, resource_column: str) -> tuple[str, str]:
    """Return ``(table, resource_column)`` only when they name a known assignment table and its resource column."""
    if _ASSIGNMENT_RESOURCE_COLUMNS.get(table) != resource_column:
        raise ValueError(f"Unknown assignment table/column {table!r}.{resource_column!r}")
    return table, resource_column


async def lock_active_agents_in_session(session: AsyncSession, agent_ids: Sequence[str]) -> None:
    """Share-lock ``agent_ids`` for a new assignment, or raise ``AgentsNotFoundError`` naming the missing ones."""
    active = set(
        (
            await session.execute(
                text("SELECT id FROM agents WHERE id = ANY(CAST(:ids AS text[])) AND archived_at IS NULL FOR SHARE"),
                {"ids": list(agent_ids)},
            )
        ).scalars()
    )
    missing = tuple(agent_id for agent_id in agent_ids if agent_id not in active)
    if missing:
        raise AgentsNotFoundError(missing)


class _GuardrailSettingsRow(TypedDict):
    slug: str
    policy: str | None
    model: str | None
    config: JsonObject
    replacement_message: str
    cadence: str
    check_every_n_messages: int
    on_violation: str


class ActiveGuardrailRow(_GuardrailSettingsRow):
    stage: str
    execution_mode: str
    evaluator_type: str
    available: bool


class GuardrailInstanceRow(_GuardrailSettingsRow):
    instance_id: uuid.UUID
    guardrail_id: str
    is_active: bool
    assignment_source: str
    created_by_user_id: str | None
    updated_by_user_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AgentAssignmentStore:
    db: PostgreSQLSessionPool

    async def get_agent_tool_configs(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> dict[str, JsonObject]:
        """Get config for all tools assigned to an agent. Returns {tool_name: config_dict}."""
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    assignment_text(
                        "SELECT tools.name, agent_tools.config FROM agent_tools "
                        "JOIN tools ON tools.id = agent_tools.tool_id "
                        "WHERE agent_tools.agent_id = :agent_id AND agent_tools.archived_at IS NULL"
                    ),
                    {"agent_id": agent_id},
                )
                configs: dict[str, JsonObject] = {}
                for row in result.fetchall():
                    cfg = row[1]
                    if not isinstance(cfg, dict):
                        raise ValueError(f"agent_tools.config for tool '{row[0]}' must be a JSON object")
                    configs[row[0]] = cfg
                return configs
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get tool configs for agent {agent_id}")
            raise

    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_knowledge_bases", "knowledge_base_id", agent_id)

    async def get_knowledge_bases_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids(
            "agent_knowledge_bases",
            "knowledge_base_id",
            agent_ids,
            session=session,
        )

    async def get_skills(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_skills", "skill_id", agent_id)

    async def get_skills_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_skills", "skill_id", agent_ids, session=session)

    async def get_artifacts(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_artifacts", "artifact_id", agent_id)

    async def get_artifacts_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_artifacts", "artifact_id", agent_ids, session=session)

    async def list_active_agent_guardrails(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[ActiveGuardrailRow]:
        """Active instances for runtime enforcement: the catalog's code-owned fields plus the instance settings.

        A run bound to a proposed setup of ``agent_id`` reads the setup's instances in place of the saved ones.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    assignment_text(
                        """
                        SELECT g.slug, g.stage, g.execution_mode, g.evaluator_type, g.available,
                               a.policy, a.model, a.config, a.replacement_message, a.cadence,
                               a.check_every_n_messages, a.on_violation
                        FROM agent_guardrails a
                        JOIN guardrails g ON g.id = a.guardrail_id AND g.archived_at IS NULL
                        WHERE a.agent_id = :agent_id AND a.archived_at IS NULL
                        ORDER BY g.slug
                        """
                    ),
                    {"agent_id": agent_id},
                )
                return [cast(ActiveGuardrailRow, dict(row._mapping)) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list active guardrails for agent {agent_id}")
            raise

    async def list_agent_guardrail_instances(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[GuardrailInstanceRow]:
        """Return active, agent-owned guardrail instance rows for the settings UI."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"""
                        SELECT {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                        FROM agent_guardrails a
                        JOIN guardrails g ON g.id = a.guardrail_id AND g.archived_at IS NULL
                        WHERE a.agent_id = :agent_id AND a.archived_at IS NULL
                        ORDER BY g.slug
                        """  # noqa: S608  # QRY-5[module-constant]: _AGENT_GUARDRAIL_INSTANCE_COLUMNS module constant
                    ),
                    {"agent_id": agent_id},
                )
                return [cast(GuardrailInstanceRow, dict(row._mapping)) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list guardrail instances for agent {agent_id}")
            raise

    async def get_agent_guardrail_instance(
        self, agent_id: str, guardrail_slug: str, *, session: AsyncSession | None = None
    ) -> GuardrailInstanceRow | None:
        """Return one active, agent-owned guardrail instance by its guardrail's slug."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"""
                        SELECT {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                        FROM agent_guardrails a
                        JOIN guardrails g ON g.id = a.guardrail_id AND g.archived_at IS NULL
                        WHERE a.agent_id = :agent_id AND g.slug = :guardrail_slug AND a.archived_at IS NULL
                        """  # noqa: S608  # QRY-5[module-constant]: _AGENT_GUARDRAIL_INSTANCE_COLUMNS module constant
                    ),
                    {"agent_id": agent_id, "guardrail_slug": guardrail_slug},
                )
                row = result.fetchone()
                return cast(GuardrailInstanceRow, dict(row._mapping)) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get guardrail instance {guardrail_slug!r} for agent {agent_id}")
            raise

    async def _get_resource_ids(
        self, table: str, resource_col: str, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[str]:
        table, resource_col = _assignment_identifiers(table, resource_col)
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    assignment_text(
                        f"SELECT {resource_col}::text FROM {table} "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        f"WHERE agent_id = :agent_id AND archived_at IS NULL ORDER BY {resource_col}"
                    ),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get {resource_col}s for agent {agent_id}")
            raise

    async def _get_resource_ids_by_agent_ids(
        self,
        table: str,
        resource_col: str,
        agent_ids: list[str],
        *,
        session: AsyncSession | None = None,
    ) -> dict[str, list[str]]:
        """Return active resource IDs grouped for every requested agent."""
        table, resource_col = _assignment_identifiers(table, resource_col)
        resources_by_agent_id = {agent_id: [] for agent_id in agent_ids}
        if not agent_ids:
            return resources_by_agent_id
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    assignment_text(
                        f"SELECT agent_id, {resource_col}::text FROM {table} "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        f"WHERE agent_id = ANY(CAST(:agent_ids AS text[])) AND archived_at IS NULL "
                        f"ORDER BY agent_id, {resource_col}"
                    ),
                    {"agent_ids": agent_ids},
                )
                for agent_id, resource_id in result.fetchall():
                    resources_by_agent_id[agent_id].append(resource_id)
                return resources_by_agent_id
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get {resource_col}s for agents {agent_ids!r}")
            raise

    async def get_agent_refs_by_kb(self, kb_ids: list[str]) -> dict[str, list[AgentRef]]:
        return await self._get_agent_refs_by_resource("agent_knowledge_bases", "knowledge_base_id", kb_ids)

    async def get_agent_refs_by_tool(
        self, tool_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[AgentRef]]:
        return await self._get_agent_refs_by_resource("agent_tools", "tool_id", tool_ids, session=session)

    async def get_agent_refs_by_skill(
        self, skill_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[AgentRef]]:
        return await self._get_agent_refs_by_resource("agent_skills", "skill_id", skill_ids, session=session)

    async def get_agent_refs_by_guardrail(
        self, guardrail_slugs: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[AgentRef]]:
        """``{guardrail_slug: [AgentRef, ...]}`` for active assignments to active agents, sorted by agent name."""
        mapping: dict[str, list[AgentRef]] = {slug: [] for slug in guardrail_slugs}
        if not guardrail_slugs:
            return mapping
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        "SELECT g.slug, a.id::text, a.name "
                        "FROM agent_guardrails j JOIN agents a ON a.id = j.agent_id "
                        "JOIN guardrails g ON g.id = j.guardrail_id AND g.archived_at IS NULL "
                        "WHERE j.archived_at IS NULL AND a.archived_at IS NULL "
                        "AND g.slug = ANY(:slugs) "
                        "ORDER BY g.slug, a.name"
                    ),
                    {"slugs": guardrail_slugs},
                )
                for slug, agent_id, agent_name in result.all():
                    mapping[slug].append(AgentRef(id=agent_id, name=agent_name))
            return mapping
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agents for guardrails {guardrail_slugs!r}")
            raise

    async def get_agent_refs_by_artifact(
        self, artifact_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[AgentRef]]:
        return await self._get_agent_refs_by_resource("agent_artifacts", "artifact_id", artifact_ids, session=session)

    async def _get_agent_refs_by_resource(
        self,
        table: str,
        resource_col: str,
        resource_ids: list[str],
        *,
        session: AsyncSession | None = None,
    ) -> dict[str, list[AgentRef]]:
        """``{resource_id: [AgentRef, ...]}`` for the given junction table.

        Joins ``<table>`` to ``agents`` and returns active bindings only,
        sorted by agent name within each resource. Every input id is keyed
        in the result (empty list when no active bindings) so callers can
        index without ``.get`` defaults.
        """
        table, resource_col = _assignment_identifiers(table, resource_col)
        mapping: dict[str, list[AgentRef]] = {rid: [] for rid in resource_ids}
        if not resource_ids:
            return mapping
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"SELECT j.{resource_col}::text, a.id::text, a.name "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        f"FROM {table} j JOIN agents a ON a.id = j.agent_id "
                        f"WHERE j.archived_at IS NULL AND a.archived_at IS NULL "
                        f"AND j.{resource_col} = ANY(:ids) "
                        f"ORDER BY j.{resource_col}, a.name"
                    ),
                    {"ids": [uuid.UUID(rid) for rid in resource_ids]},
                )
                for resource_id, agent_id, agent_name in result.all():
                    mapping[resource_id].append(AgentRef(id=agent_id, name=agent_name))
            return mapping
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agents for {resource_col}s {resource_ids!r}")
            raise
