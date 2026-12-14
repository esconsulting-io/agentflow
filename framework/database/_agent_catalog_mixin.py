# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, cast
import uuid

from sqlalchemy import desc, func, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config.agent_execution import DEFAULT_MAX_TURNS
from framework.agents.configuration_errors import AgentConfigurationConflict
from framework.database._mixin_contract import AgentCatalogHost
from framework.database._postgresql_helpers import _validate_agent_name
from framework.database.agent_definition_history import (
    AgentDefinitionRevisionConflict,
    agent_definition_document,
    retain_agent_definition_change,
)
from framework.database.migration_models import Agent
from framework.database.proposed_assignments import assignment_text
from framework.knowledge.retrieval_mode import DEFAULT_RETRIEVAL_MODE
from framework.llm.llm_config import (
    TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS,
    apply_llm_config_update,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import (
    SYSTEM_AGENT_OVERRIDDEN_FIELDS,
    AgentConfig,
)
from framework.observability.usage_context import is_reserved_usage_agent_name
from framework.services.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    lock_catalog_resource_assignments,
    require_private_tools_stay_with_their_creator,
    validate_tool_assignment_ids,
)
from framework.services.agent_tool_requirements import (
    RequiredToolError,
    get_agent_tool_requirements,
    require_resource_not_included,
    sync_agent_tool_requirements,
)
from framework.services.catalog_agent_associations import AgentRef
from framework.services.execution_locks import acquire_locks, agent_lock_key, tool_lock_key
from framework.services.resource_dependencies import tool_companions
from framework.tools.assignment import (
    ASSIGNMENT_OVERRIDE_KEYS,
    SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    USER_ASSIGNMENT_SOURCE,
    ToolAssignmentSource,
)
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope

logger = get_logger()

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


async def require_agent_name_available(
    session: AsyncSession,
    *,
    name: str,
    exclude_agent_id: str | None = None,
) -> None:
    """Enforce reserved and unique agent names within a tenant DB."""
    agent_name = _validate_agent_name(name)
    if is_reserved_usage_agent_name(agent_name):
        raise AgentConfigurationConflict(f"Agent name '{agent_name}' is reserved")

    stmt = select(Agent.id).where(func.lower(Agent.name) == agent_name.lower())
    if exclude_agent_id:
        stmt = stmt.where(Agent.id != exclude_agent_id)
    stmt = stmt.limit(1)

    existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
    if existing_agent_id:
        raise AgentConfigurationConflict(f"Agent name '{agent_name}' is already in use")


def _assignment_identifiers(table: str, resource_column: str) -> tuple[str, str]:
    """Return ``(table, resource_column)`` only when they name a known assignment table and its resource column."""
    if _ASSIGNMENT_RESOURCE_COLUMNS.get(table) != resource_column:
        raise ValueError(f"Unknown assignment table/column {table!r}.{resource_column!r}")
    return table, resource_column


@dataclass(frozen=True)
class _LinkLifecycle:
    """How one assignment table spells a live link, as SQL fragments.

    ``archived_at`` tables (CQ-093 expand: NULL = linked, set = removed; the row stays) and the legacy ``is_active``
    tables share the assign/unassign/read helpers below; each table's fragments come from here so a helper never
    spells liveness itself.
    """

    archived: bool

    def live(self, alias: str = "") -> str:
        """Predicate: the link row (optionally qualified by ``alias``) is live."""
        prefix = f"{alias}." if alias else ""
        return f"{prefix}archived_at IS NULL" if self.archived else f"{prefix}is_active = true"

    @property
    def archive(self) -> str:
        """SET fragment that removes the link; an already-removed link keeps its removal time."""
        return "archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP)" if self.archived else "is_active = false"

    @property
    def restore(self) -> str:
        """SET fragment that makes the link live again on the existing row."""
        return "archived_at = NULL" if self.archived else "is_active = true"

    def live_when(self, condition: str) -> str:
        """SET fragment that leaves the link live exactly when ``condition`` holds."""
        if self.archived:
            return f"archived_at = CASE WHEN {condition} THEN NULL ELSE COALESCE(archived_at, CURRENT_TIMESTAMP) END"
        return f"is_active = ({condition})"

    @property
    def insert_column(self) -> str:
        """Extra INSERT column for a new live link (an ``archived_at`` row is live by default)."""
        return "" if self.archived else ", is_active"

    @property
    def insert_value(self) -> str:
        return "" if self.archived else ", true"


# agent_skills and agent_artifacts carry archived_at (migration 0484), agent_tools (migration 0485) and
# agent_knowledge_bases (migration 0487) too: every assignment table now does.
_ARCHIVED_AT_ASSIGNMENT_TABLES = frozenset({"agent_skills", "agent_artifacts", "agent_tools", "agent_knowledge_bases"})


def _link_lifecycle(table: str) -> _LinkLifecycle:
    return _LinkLifecycle(archived=table in _ARCHIVED_AT_ASSIGNMENT_TABLES)


class _AgentCatalogMixin(AgentCatalogHost):
    @staticmethod
    async def lock_agent_model_policy_in_session(session: AsyncSession) -> None:
        """Take the policy lock before any agent/resource locks in a selection write."""
        from framework.services.tenant_llm_service import (  # noqa: PLC0415  # LAYER-1: services.tenant_llm_service imports framework.database back (cycle)
            get_tenant_llm_service,
        )

        await get_tenant_llm_service()._lock_model_policy_state_in_session(session)

    @staticmethod
    async def _validate_agent_model_change_in_session(
        session: AsyncSession, current: Agent | None, llm_config: dict[str, Any], is_active: bool
    ) -> None:
        model = llm_config.get("model")
        if is_active and (current is None or not current.is_live or model != current.llm_config.get("model")):
            # Import at the call boundary: tenant routing also imports this catalog.
            from framework.services.tenant_llm_service import (  # noqa: PLC0415  # LAYER-1: services.tenant_llm_service imports framework.database back (cycle)
                get_tenant_llm_service,
            )

            await get_tenant_llm_service().validate_agent_model_selection_in_session(session, model)

    async def apply_resource_assignment_exclusions(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
        session: AsyncSession | None = None,
    ) -> None:
        """Apply installation exclusions to system agents in at most two statements."""
        if not skill_assignments and not artifact_assignments:
            return
        async with write_scope(self, session) as session:
            for table, column, assignments in (
                ("agent_skills", "skill_id", skill_assignments),
                ("agent_artifacts", "artifact_id", artifact_assignments),
            ):
                if assignments:
                    await session.execute(
                        text(
                            f"UPDATE {table} AS assignment SET archived_at = CURRENT_TIMESTAMP "  # noqa: S608  # QRY-5[fixed-identifier]: table/column come from the literal tuples of this loop
                            "FROM agents AS agent, jsonb_to_recordset(CAST(:bindings AS jsonb)) "
                            "AS binding(agent_name text, resource_id text) "
                            "WHERE assignment.agent_id = agent.id AND agent.name = binding.agent_name "
                            f"AND assignment.{column} = CAST(binding.resource_id AS uuid) "
                            "AND agent.is_system_agent = true AND assignment.archived_at IS NULL"
                        ),
                        {
                            "bindings": json.dumps(
                                [{"agent_name": name, "resource_id": rid} for name, rid in assignments]
                            )
                        },
                    )

    async def create_agent_in_session(self, session: AsyncSession, agent: AgentConfig) -> Agent:
        agent_name = _validate_agent_name(agent.name)
        await require_agent_name_available(session, name=agent_name)
        await self.lock_agent_model_policy_in_session(session)
        await acquire_locks(session, [agent_lock_key(agent.id)])
        await self._validate_agent_model_change_in_session(session, None, agent.llm_config, agent.is_active)
        db_agent = Agent(
            id=agent.id,
            name=agent_name,
            description=agent.description,
            icon=agent.icon,
            created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
            is_system_agent=agent.is_system_agent,
            sub_agent_count=agent.sub_agent_count,
            llm_config=agent.llm_config,
            memory_policy=agent.memory_policy.model_dump(),
            retrieval_mode=agent.retrieval_mode,
            additional_context=agent.additional_context,
            max_turns=agent.max_turns,
            voice=agent.voice,
            style=agent.style,
            verbosity=agent.verbosity,
            prompt_chips=[chip.model_dump() for chip in agent.prompt_chips] if agent.prompt_chips is not None else None,
            kb_retrieval_options=agent.kb_retrieval_options.model_dump(),
            keep_messages=agent.keep_messages,
            extra_metadata={
                **(agent.metadata or {}),
                **({"label": agent.label} if agent.label is not None else {}),
                **({"icon_color": agent.icon_color} if agent.icon_color is not None else {}),
            },
            created_at=agent.created_at,
            updated_at=agent.updated_at,
            archived_at=None if agent.is_active else utc_now_aware(),
            available=agent.available,
        )
        session.add(db_agent)
        return db_agent

    async def create_agent(self, agent: AgentConfig, *, session: AsyncSession | None = None) -> AgentConfig:
        """Create a new agent."""
        try:
            async with write_scope(self, session) as session:
                db_agent = await self.create_agent_in_session(session, agent)
                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create agent {agent.id}")
            raise

    async def get_agent(
        self, agent_id: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> AgentConfig | None:
        """Get an agent by ID."""
        try:
            async with session_scope(self, session) as scoped_session:
                db_agent = await scoped_session.get(
                    Agent, agent_id, with_for_update=for_update, populate_existing=for_update
                )
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agent {agent_id}")
            raise

    async def get_agent_by_name(self, name: str, *, session: AsyncSession | None = None) -> AgentConfig | None:
        """Get an agent by name."""
        try:
            async with session_scope(self, session) as scoped:
                agent_name = _validate_agent_name(name)
                stmt = select(Agent).where(
                    func.lower(Agent.name) == agent_name.lower(),
                    Agent.live(),
                )
                result = await scoped.execute(stmt)
                db_agent = result.scalar_one_or_none()
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agent by name {name}")
            raise

    async def _update_agent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        updates: dict[str, Any],
        *,
        metadata_patch: dict[str, Any] | None = None,
        admin_settings_update: bool = False,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
    ) -> Agent | None:
        if "revision" in updates:
            raise ValueError("Agent definition revision is server-managed")
        if "llm_config" in updates or updates.get("is_active") is True:
            await self.lock_agent_model_policy_in_session(session)
        await acquire_locks(session, [agent_lock_key(agent_id)])
        db_agent = await session.get(Agent, agent_id, with_for_update=True, populate_existing=True)
        if not db_agent:
            return None
        current_revision = cast(int, db_agent.revision)
        if expected_revision is not None and current_revision != expected_revision:
            raise AgentDefinitionRevisionConflict(current_revision)
        before_definition = agent_definition_document(db_agent)
        if "name" in updates:
            agent_name = _validate_agent_name(updates["name"])
            updates["name"] = agent_name
            if agent_name.lower() != (db_agent.name or "").lower():
                await require_agent_name_available(session, name=agent_name, exclude_agent_id=agent_id)
        overridden_fields = updates.keys() | (metadata_patch or {}).keys()
        if admin_settings_update and "llm_config" in updates:
            current_config = db_agent.llm_config
            config = apply_llm_config_update(current_config, updates["llm_config"])
            model_settings_changed = any(
                current_config.get(key) != config.get(key)
                for key in (current_config.keys() | config.keys()) - TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS
            )
            if not model_settings_changed:
                overridden_fields.discard("llm_config")
            updates = {**updates, "llm_config": config}
        await self._validate_agent_model_change_in_session(
            session,
            db_agent,
            updates.get("llm_config", db_agent.llm_config),
            updates.get("is_active", db_agent.is_live),
        )
        remember_overrides = admin_settings_update and cast(bool, db_agent.is_system_agent)
        if metadata_patch or remember_overrides:
            saved_metadata = cast(dict[str, Any] | None, db_agent.extra_metadata)
            metadata = {**(saved_metadata or {}), **(metadata_patch or {})}
            clear_label = metadata_patch is not None and "label" in metadata_patch and metadata["label"] is None
            if remember_overrides:
                overrides = set(metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS, ())) | overridden_fields
                if clear_label:
                    overrides.discard("label")
                metadata[SYSTEM_AGENT_OVERRIDDEN_FIELDS] = sorted(overrides)
            if clear_label:
                del metadata["label"]
            updates = {**updates, "metadata": metadata}
        updates = dict(updates)
        if "is_active" in updates:
            db_agent.set_live(bool(updates.pop("is_active")))
        self._apply_updates(db_agent, updates)
        retain_agent_definition_change(session, db_agent, before_definition, actor_user_id)
        db_agent.updated_at = utc_now_aware()
        return db_agent

    async def update_agent(
        self, agent_id: str, updates: dict[str, Any], *, session: AsyncSession | None = None
    ) -> AgentConfig | None:
        """Update an agent."""
        try:
            async with write_scope(self, session) as session:
                db_agent = await self._update_agent_in_session(session, agent_id, updates)
                if db_agent is None:
                    return None
                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update agent {agent_id}")
            raise

    async def _replace_agent_resource_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        table: str,
        resource_column: str,
        resource_ids: list[str],
        *,
        assignment_source: ToolAssignmentSource | None = None,
    ) -> None:
        table, resource_column = _assignment_identifiers(table, resource_column)
        lifecycle = _link_lifecycle(table)
        selected = f"({resource_column} = ANY(CAST(:resource_ids AS uuid[])))"
        await session.execute(
            text(
                f"UPDATE {table} SET {lifecycle.live_when(selected)}, "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                "updated_at = CURRENT_TIMESTAMP WHERE agent_id = :agent_id "
                f"AND ({lifecycle.live()}) IS DISTINCT FROM {selected}"
            ),
            {"agent_id": agent_id, "resource_ids": resource_ids},
        )
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        # An explicitly submitted selection is user-owned even if its value is unchanged.
        # Managed reconciliation cannot demote a retained user decision.
        source_update = (
            f", assignment_source = CASE WHEN {table}.assignment_source = 'user' THEN 'user' "
            "ELSE EXCLUDED.assignment_source END"
            if assignment_source is not None
            else ""
        )
        source_changed = (
            f" OR ({table}.assignment_source = 'system_default' AND EXCLUDED.assignment_source = 'user')"
            if assignment_source is not None
            else ""
        )
        await session.execute(
            text(
                f"INSERT INTO {table} (agent_id, {resource_column}{lifecycle.insert_column}{source_column}) "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                f"SELECT :agent_id, desired.resource_id{lifecycle.insert_value}{source_value} "
                f"FROM unnest(CAST(:resource_ids AS uuid[])) AS desired(resource_id) "
                f"ON CONFLICT (agent_id, {resource_column}) DO UPDATE SET "
                f"{lifecycle.restore}{source_update}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE NOT ({lifecycle.live(table)}){source_changed}"
            ),
            {
                "agent_id": agent_id,
                "resource_ids": resource_ids,
                **({"assignment_source": assignment_source} if assignment_source is not None else {}),
            },
        )

    async def _replace_agent_artifact_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        artifact_ids: list[str],
        *,
        assignment_source: ToolAssignmentSource = USER_ASSIGNMENT_SOURCE,
    ) -> None:
        await self._replace_agent_resource_assignments_in_session(
            session, agent_id, "agent_artifacts", "artifact_id", artifact_ids, assignment_source=assignment_source
        )

    async def replace_agent_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        artifact_assignment_source: ToolAssignmentSource = USER_ASSIGNMENT_SOURCE,
        tool_approval_overrides: dict[str, bool] | None = None,
    ) -> None:
        await lock_catalog_resource_assignments(
            session, knowledge_base_ids=kb_ids, skill_ids=skill_ids, artifact_ids=artifact_ids, tool_ids=tool_ids
        )
        await acquire_locks(session, [agent_lock_key(agent_id)])
        resources = (
            ("agent_knowledge_bases", "knowledge_base_id", kb_ids),
            ("agent_skills", "skill_id", skill_ids),
        )
        for table, column, resource_ids in resources:
            if resource_ids is not None:
                await self._replace_agent_resource_assignments_in_session(
                    session,
                    agent_id,
                    table,
                    column,
                    resource_ids,
                    assignment_source=USER_ASSIGNMENT_SOURCE if table == "agent_skills" else None,
                )
        if artifact_ids is not None:
            await self._replace_agent_artifact_assignments_in_session(
                session,
                agent_id,
                artifact_ids,
                assignment_source=artifact_assignment_source,
            )
        if tool_ids is not None:
            await self._replace_agent_tool_assignments_in_session(
                session,
                agent_id,
                tool_ids,
            )
        else:
            await sync_agent_tool_requirements(self, agent_ids=[agent_id], session=session)
        if tool_approval_overrides:
            if any(type(value) is not bool for value in tool_approval_overrides.values()):
                raise ValueError("Tool approval overrides must contain exact booleans")
            result = await session.execute(
                text("""
                    UPDATE agent_tools AS assignment
                    SET config = jsonb_set(
                            COALESCE(assignment.config, '{}'::jsonb), '{require_approval}', incoming.value),
                        updated_at = CURRENT_TIMESTAMP
                    FROM jsonb_each(CAST(:overrides AS jsonb)) AS incoming
                    WHERE assignment.agent_id = :agent_id
                      AND assignment.tool_id = CAST(incoming.key AS uuid)
                      AND assignment.archived_at IS NULL
                    RETURNING assignment.tool_id::text
                """),
                {"agent_id": agent_id, "overrides": json.dumps(tool_approval_overrides)},
            )
            missing = sorted(set(tool_approval_overrides) - set(result.scalars().all()))
            if missing:
                raise InvalidToolAssignmentsError(
                    f"Active tool assignment '{missing[0]}' not found for agent '{agent_id}'"
                )

    async def update_agent_configuration_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        updates: dict[str, Any],
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        metadata_patch: dict[str, Any] | None = None,
        admin_settings_update: bool = False,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
    ) -> AgentConfig | None:
        await lock_catalog_resource_assignments(
            session, knowledge_base_ids=kb_ids, skill_ids=skill_ids, artifact_ids=artifact_ids, tool_ids=tool_ids
        )
        db_agent = (
            await self._update_agent_in_session(
                session,
                agent_id,
                updates,
                metadata_patch=metadata_patch,
                admin_settings_update=admin_settings_update,
                expected_revision=expected_revision,
                actor_user_id=actor_user_id,
            )
            if updates or metadata_patch
            else await session.get(Agent, agent_id)
        )
        if db_agent is None:
            return None
        await self.replace_agent_assignments_in_session(
            session,
            agent_id,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            tool_approval_overrides=tool_approval_overrides,
        )
        return self._agent_to_data(db_agent)

    async def list_agent_identities(self, *, session: AsyncSession | None = None) -> list[tuple[str, str]]:
        """Read active names and IDs without hydrating executable agent configuration."""
        async with session_scope(self, session) as scoped:
            rows = await scoped.execute(
                select(Agent.id, Agent.name).where(Agent.live()).order_by(desc(Agent.updated_at))
            )
            return [(row.id, row.name) for row in rows]

    async def list_agents(
        self, limit: int | None = 50, active_only: bool = True, *, session: AsyncSession | None = None
    ) -> list[AgentConfig]:
        """List the most recently updated agents, up to ``limit``."""
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.live())

                stmt = stmt.order_by(desc(Agent.updated_at))
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await scoped_session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            e.add_note("Failed to list agents")
            raise

    async def delete_agent(self, agent_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete an agent."""
        try:
            async with write_scope(self, session) as session:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                row = await session.get(Agent, agent_id)
                if not row:
                    return False
                parents = list(
                    (
                        await session.execute(
                            text("SELECT parent_id FROM agent_subagents WHERE child_id = :agent_id"),
                            {"agent_id": agent_id},
                        )
                    ).scalars()
                )
                await acquire_locks(session, [agent_lock_key(parent_id) for parent_id in parents])
                await session.delete(row)
                await session.flush()
                await sync_agent_tool_requirements(self, agent_ids=parents, session=session)
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete agent {agent_id}")
            raise

    async def upsert_agent(
        self,
        agent_data: dict[str, Any],
        *,
        clear_none_keys: set[str] | None = None,
        preserve_system_overrides: bool = False,
        session: AsyncSession | None = None,
    ) -> AgentConfig:
        """
        Insert or update an agent based on agent_id or name.

        If agent_id is provided and exists, updates that agent.
        If name is provided and exists, updates that agent.
        Otherwise, creates a new agent.

        System bootstrap uses this path for code-owned defaults, which retain
        runtime model fallback. Admin model selections use create/update instead.

        Args:
            agent_data: Dictionary with agent fields. Must include either 'agent_id' or 'name'.
            clear_none_keys: Field keys whose explicit ``None`` values should clear existing DB values.

        Returns:
            The created or updated AgentConfig.
        """
        if "revision" in agent_data:
            raise ValueError("Agent definition revision is server-managed")
        if clear_none_keys is not None and (
            not isinstance(clear_none_keys, set) or any(not isinstance(key, str) for key in clear_none_keys)
        ):
            raise TypeError("clear_none_keys must be a set[str] when provided")

        try:
            async with write_scope(self, session) as session:
                await self.lock_agent_model_policy_in_session(session)
                db_agent = None

                # Try to find existing agent by ID first, then by name
                if agent_data.get("agent_id"):
                    db_agent = await session.get(Agent, agent_data["agent_id"])

                if not db_agent and agent_data.get("name"):
                    agent_name = _validate_agent_name(agent_data["name"])
                    stmt = select(Agent).where(func.lower(Agent.name) == agent_name.lower())
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()

                now = utc_now_aware()

                if db_agent:
                    await acquire_locks(session, [agent_lock_key(str(db_agent.id))])
                    await session.refresh(db_agent)
                    requested_name = agent_data.get("name")
                    if requested_name is not None:
                        agent_name = _validate_agent_name(requested_name)
                        agent_data["name"] = agent_name
                        if agent_name.lower() != (db_agent.name or "").lower():
                            await require_agent_name_available(
                                session,
                                name=agent_name,
                                exclude_agent_id=str(db_agent.id),
                            )

                    if preserve_system_overrides and cast(bool, db_agent.is_system_agent):
                        current_metadata = cast(dict[str, Any], db_agent.extra_metadata or {})
                        overridden = set(current_metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS, ()))
                        defaults = agent_data["metadata"]
                        agent_data = {key: value for key, value in agent_data.items() if key not in overridden}
                        agent_data["metadata"] = {
                            **current_metadata,
                            **{key: value for key, value in defaults.items() if key not in overridden},
                        }

                    # Bootstrap persists code-owned defaults, which may rely on
                    # runtime fallback (for example GPT defaults on a Bedrock-only
                    # installation). Admin selections use create/update instead.
                    # Keep the policy lock so bootstrap and removal still serialize.
                    # Update existing agent
                    before_definition = agent_definition_document(db_agent)
                    if agent_data.get("is_active") is not None:
                        db_agent.set_live(bool(agent_data["is_active"]))
                    self._apply_updates(
                        db_agent,
                        agent_data,
                        skip_keys={"agent_id", "created_at", "is_active"},
                        skip_none=True,
                        allow_none_keys=clear_none_keys,
                    )
                    retain_agent_definition_change(session, db_agent, before_definition, None)
                    # A cold worker may converge the same definition while a
                    # parent holds its execution-policy fingerprint.
                    if session.is_modified(db_agent, include_collections=False):
                        db_agent.updated_at = now
                        logger.debug(f"Updated agent '{db_agent.name}' (ID: {db_agent.id})")
                else:
                    # Create new agent

                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    await acquire_locks(session, [agent_lock_key(str(agent_id))])
                    agent_name = _validate_agent_name(agent_data.get("name"))
                    await require_agent_name_available(session, name=agent_name)

                    db_agent = Agent(
                        id=agent_id,
                        name=agent_name,
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        created_by_user_id=agent_data.get("created_by_user_id"),  # Auth0 user ID string
                        is_system_agent=agent_data.get("is_system_agent", True),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config", {}),
                        additional_context=agent_data.get("additional_context"),
                        retrieval_mode=agent_data.get("retrieval_mode", DEFAULT_RETRIEVAL_MODE),
                        max_turns=agent_data.get("max_turns", DEFAULT_MAX_TURNS),
                        voice=agent_data.get("voice", "default"),
                        style=agent_data.get("style", "default"),
                        verbosity=agent_data.get("verbosity", "medium"),
                        prompt_chips=agent_data.get("prompt_chips"),
                        kb_retrieval_options=agent_data.get("kb_retrieval_options", {}),
                        keep_messages=agent_data.get("keep_messages", 5),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        archived_at=None if agent_data.get("is_active", True) else now,
                    )
                    session.add(db_agent)
                    logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.id})")

                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            e.add_note("Failed to upsert agent")
            raise

    async def count_agents(self, *, session: AsyncSession | None = None) -> int:
        """Return the total number of agents."""
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(select(func.count(Agent.id)))
                return result.scalar_one()
        except SQLAlchemyError as e:
            e.add_note("Failed to count agents")
            raise

    async def assign_tool_to_agent(
        self,
        agent_id: str,
        tool_id: str,
        overrides: dict[str, Any] | None = None,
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
            async with write_scope(self, session) as session:
                return await self._assign_tool_to_agent_in_session(session, agent_id, tool_id, overrides)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to assign tool '{tool_id}' to agent {agent_id}")
            raise

    async def _assign_tool_to_agent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        tool_id: str,
        overrides: dict[str, Any] | None,
    ) -> bool:
        await self.assign_tool_to_agents([agent_id], tool_id, overrides=overrides, session=session)
        return True

    async def assign_tool_to_agents(
        self,
        agent_ids: list[str],
        tool_id: str,
        *,
        session: AsyncSession,
        overrides: dict[str, Any] | None = None,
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
                "assignment_source": USER_ASSIGNMENT_SOURCE,
                "companion_owners": list(tool_companions()),
            },
        )
        assignments = result.scalars().all()
        if len(assignments) != len(agent_ids):
            raise ValueError(f"Cannot assign tool '{tool_id}': available tool or agent not found")
        if any(assignments):
            await sync_agent_tool_requirements(self, agent_ids=agent_ids, session=session)

    async def unassign_tool_from_agent(
        self, agent_id: str, tool_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Persist a user-owned removed (archived) tool assignment; the row stays."""
        try:
            async with write_scope(self, session) as session:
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
                        "assignment_source": USER_ASSIGNMENT_SOURCE,
                    },
                )
                if result.scalar_one_or_none() is None:
                    raise ValueError(
                        f"Cannot unassign tool '{tool_id}' from agent '{agent_id}': tool or active agent not found"
                    )
                await sync_agent_tool_requirements(self, agent_ids=[agent_id], session=session)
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
        await sync_agent_tool_requirements(self, agent_ids=[agent_id], session=session)

    async def get_agent_tool_configs(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> dict[str, dict[str, Any]]:
        """Get config for all tools assigned to an agent. Returns {tool_name: config_dict}."""
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    assignment_text(
                        "SELECT tools.name, agent_tools.config FROM agent_tools "
                        "JOIN tools ON tools.id = agent_tools.tool_id "
                        "WHERE agent_tools.agent_id = :agent_id AND agent_tools.archived_at IS NULL"
                    ),
                    {"agent_id": agent_id},
                )
                configs: dict[str, dict[str, Any]] = {}
                for row in result.fetchall():
                    cfg = row[1]
                    if not isinstance(cfg, dict):
                        raise ValueError(f"agent_tools.config for tool '{row[0]}' must be a JSON object")
                    configs[row[0]] = cfg
                return configs
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get tool configs for agent {agent_id}")
            raise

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

    async def assign_skill(self, agent_id: str, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._assign_resource(
            "agent_skills", "skill_id", [agent_id], skill_id, assignment_source=USER_ASSIGNMENT_SOURCE, session=session
        )

    async def assign_skill_to_agents(self, agent_ids: list[str], skill_id: str, *, session: AsyncSession) -> None:
        """Attach an explicit skill selection and converge all selected agents together."""
        if not agent_ids:
            return
        await self.lock_active_agents_in_session(session, agent_ids)
        await self._assign_resource(
            "agent_skills", "skill_id", agent_ids, skill_id, assignment_source=USER_ASSIGNMENT_SOURCE, session=session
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

        async with write_scope(self, session) as session:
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
                        "SELECT CAST(binding.agent_id AS uuid), CAST(binding.resource_id AS uuid), :assignment_source "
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
                        "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                    },
                )
                inserted_artifacts = len(result.all())

            return inserted_skills, inserted_artifacts

    async def unassign_skill(self, agent_id: str, skill_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._unassign_resource(
            "agent_skills", "skill_id", agent_id, skill_id, assignment_source=USER_ASSIGNMENT_SOURCE, session=session
        )

    async def get_skills(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_skills", "skill_id", agent_id)

    async def get_skills_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_skills", "skill_id", agent_ids, session=session)

    async def assign_artifact(self, agent_id: str, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._assign_resource(
            "agent_artifacts",
            "artifact_id",
            [agent_id],
            artifact_id,
            assignment_source=USER_ASSIGNMENT_SOURCE,
            session=session,
        )

    async def unassign_artifact(self, agent_id: str, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        return await self._unassign_resource(
            "agent_artifacts",
            "artifact_id",
            agent_id,
            artifact_id,
            assignment_source=USER_ASSIGNMENT_SOURCE,
            session=session,
        )

    async def get_artifacts(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_artifacts", "artifact_id", agent_id)

    async def get_artifacts_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_artifacts", "artifact_id", agent_ids, session=session)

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
                "assignment_source": USER_ASSIGNMENT_SOURCE,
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
                "assignment_source": USER_ASSIGNMENT_SOURCE,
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
            async with write_scope(self, session) as session:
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
                        "assignment_source": USER_ASSIGNMENT_SOURCE,
                    },
                )
                # AsyncSession.execute erases CursorResult for non-returning DML.
                return cast(CursorResult[Any], result).rowcount > 0
        except SQLAlchemyError as e:
            e.add_note(f"Failed to unassign guardrail {guardrail_slug!r} from agent {agent_id}")
            raise

    async def list_active_agent_guardrails(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[dict[str, Any]]:
        """Active instances for runtime enforcement: the catalog's code-owned fields plus the instance settings.

        A run bound to a proposed setup of ``agent_id`` reads the setup's instances in place of the saved ones.
        """
        try:
            async with session_scope(self, session) as scoped:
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
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list active guardrails for agent {agent_id}")
            raise

    async def list_agent_guardrail_instances(
        self, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[dict[str, Any]]:
        """Return active, agent-owned guardrail instance rows for the settings UI."""
        try:
            async with session_scope(self, session) as scoped_session:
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
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list guardrail instances for agent {agent_id}")
            raise

    async def get_agent_guardrail_instance(
        self, agent_id: str, guardrail_slug: str, *, session: AsyncSession | None = None
    ) -> dict[str, Any] | None:
        """Return one active, agent-owned guardrail instance by its guardrail's slug."""
        try:
            async with session_scope(self, session) as scoped_session:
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
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get guardrail instance {guardrail_slug!r} for agent {agent_id}")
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
    ) -> dict[str, Any] | None:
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
        return dict(row._mapping) if row else None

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
        lifecycle = _link_lifecycle(table)
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        source_update = ", assignment_source = EXCLUDED.assignment_source" if assignment_source is not None else ""
        try:
            async with write_scope(self, session) as session:
                await lock_catalog_resource_assignments(
                    session,
                    knowledge_base_ids=[resource_id] if table == "agent_knowledge_bases" else None,
                    skill_ids=[resource_id] if table == "agent_skills" else None,
                    artifact_ids=[resource_id] if table == "agent_artifacts" else None,
                )
                await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
                await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}{lifecycle.insert_column}{source_column}) "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                        f"SELECT agent_id, CAST(:resource_id AS uuid){lifecycle.insert_value}{source_value} "
                        "FROM unnest(CAST(:agent_ids AS text[])) AS agent_id "
                        f"ON CONFLICT (agent_id, {resource_col}) DO UPDATE SET "
                        f"{lifecycle.restore}{source_update}, updated_at = CURRENT_TIMESTAMP"
                    ),
                    {
                        "agent_ids": agent_ids,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                await sync_agent_tool_requirements(self, agent_ids=agent_ids, session=session)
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
            async with write_scope(self, session) as session:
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
                        f"UPDATE {table} SET {_link_lifecycle(table).archive}{source_update}, "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                        "updated_at = CURRENT_TIMESTAMP "
                        f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                    ),
                    {
                        "agent_id": agent_id,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                await sync_agent_tool_requirements(self, agent_ids=[agent_id], session=session)
                return cast(CursorResult[Any], result).rowcount > 0  # stubs type DML execute() as Result
        except SQLAlchemyError as e:
            e.add_note(f"Failed to unassign {resource_col}={resource_id!r} from agent {agent_id}")
            raise

    async def _get_resource_ids(
        self, table: str, resource_col: str, agent_id: str, *, session: AsyncSession | None = None
    ) -> list[str]:
        table, resource_col = _assignment_identifiers(table, resource_col)
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    assignment_text(
                        f"SELECT {resource_col}::text FROM {table} "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                        f"WHERE agent_id = :agent_id AND {_link_lifecycle(table).live()} ORDER BY {resource_col}"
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
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    assignment_text(
                        f"SELECT agent_id, {resource_col}::text FROM {table} "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers; lifecycle fragments are literals
                        f"WHERE agent_id = ANY(CAST(:agent_ids AS text[])) AND {_link_lifecycle(table).live()} "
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
            async with session_scope(self, session) as scoped_session:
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
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"SELECT j.{resource_col}::text, a.id::text, a.name "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                        f"FROM {table} j JOIN agents a ON a.id = j.agent_id "
                        f"WHERE {_link_lifecycle(table).live('j')} AND a.archived_at IS NULL "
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
