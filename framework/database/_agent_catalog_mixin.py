# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

import json
from typing import Any
import uuid

from sqlalchemy import desc, event, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_MAX_REFLECTION_ATTEMPTS, DEFAULT_MAX_TURNS
from framework.database._postgresql_helpers import _validate_agent_name
from framework.database.migration_models import Agent
from framework.guardrails.plan_cache import current_guardrail_cache_tenant, invalidate_agent_guardrail_cache
from framework.knowledge.kb_capabilities import KB_CAPABILITY_CONFIG_KEY
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import is_reserved_usage_agent_name
from framework.services.agent_resource_dependencies import AgentResourceSelection, resolve_resource_selection_in_session
from framework.services.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    _current_resource_ids_in_session,
)
from framework.services.agent_tool_assignment_service import session_scope
from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.tools.assignment import (
    SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    USER_ASSIGNMENT_SOURCE,
    ToolAssignmentSource,
)
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()

# Parked on the SQLAlchemy sync session by
# ``_AgentCatalogMixin._invalidate_guardrail_plan_cache_after_commit``.
_GUARDRAIL_BUST_LISTENING_ATTR = "_guardrail_cache_bust_listening"
_GUARDRAIL_BUST_TENANT_ATTR = "_guardrail_cache_bust_tenant"

_AGENT_GUARDRAIL_INSTANCE_COLUMNS = """
instance_id, guardrail_id, guardrail_slug, label, description,
stage, execution_mode, evaluator_type, policy, model, allowed_models,
config, replacement_message, cadence, is_active, assignment_source,
created_by_user_id, updated_by_user_id, created_at, updated_at
"""


class _AgentCatalogMixin:
    async def remove_main_agent_authoring_assignments(self) -> None:
        """Retire the former authoring grants in one bounded bootstrap transaction."""
        from config.settings import MAIN_AGENT_NAME
        from framework.agents.resource_authoring import AUTHORING_ARTIFACT_TYPES, AUTHORING_SKILL_NAMES
        from framework.artifacts.defaults import artifact_id_for
        from framework.skills.defaults import skill_id_for

        async with self.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_skills SET is_active = false WHERE is_active = true "
                    "AND agent_id IN (SELECT id FROM agents WHERE name = :agent_name AND is_system_agent = true) "
                    "AND skill_id = ANY(CAST(:resource_ids AS uuid[]))"
                ),
                {"agent_name": MAIN_AGENT_NAME, "resource_ids": [skill_id_for(name) for name in AUTHORING_SKILL_NAMES]},
            )
            await session.execute(
                text(
                    "UPDATE agent_artifacts SET is_active = false WHERE is_active = true "
                    "AND agent_id IN (SELECT id FROM agents WHERE name = :agent_name AND is_system_agent = true) "
                    "AND artifact_id = ANY(CAST(:resource_ids AS uuid[]))"
                ),
                {
                    "agent_name": MAIN_AGENT_NAME,
                    "resource_ids": [artifact_id_for(name) for name in AUTHORING_ARTIFACT_TYPES],
                },
            )
            await session.commit()

    async def _assert_agent_name_available(
        self,
        session: AsyncSession,
        *,
        name: str,
        exclude_agent_id: str | None = None,
    ) -> None:
        """Enforce reserved and unique agent names within a tenant DB."""
        agent_name = _validate_agent_name(name)
        if is_reserved_usage_agent_name(agent_name):
            raise ValueError(f"Agent name '{agent_name}' is reserved")

        stmt = select(Agent.id).where(func.lower(Agent.name) == agent_name.lower())
        if exclude_agent_id:
            stmt = stmt.where(Agent.id != exclude_agent_id)
        stmt = stmt.limit(1)

        existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
        if existing_agent_id:
            raise ValueError(f"Agent name '{agent_name}' is already in use")

    async def create_agent_in_session(self, session: AsyncSession, agent: AgentConfig) -> Agent:
        agent_name = _validate_agent_name(agent.name)
        await self._assert_agent_name_available(session, name=agent_name)
        db_agent = Agent(
            id=agent.id,
            name=agent_name,
            description=agent.description,
            icon=agent.icon,
            icon_type=agent.icon_type or "heroicon",
            created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
            is_system_agent=agent.is_system_agent,
            sub_agent_count=agent.sub_agent_count,
            llm_config=agent.llm_config,
            memory_policy=agent.memory_policy.model_dump(),
            additional_context=agent.additional_context,
            max_turns=agent.max_turns,
            voice=agent.voice,
            style=agent.style,
            verbosity=agent.verbosity,
            prompt_chips=[chip.model_dump() for chip in agent.prompt_chips] if agent.prompt_chips is not None else None,
            enable_reflection=agent.enable_reflection,
            max_reflection_attempts=agent.max_reflection_attempts,
            reflection_model=agent.reflection_model,
            reflection_criteria=agent.reflection_criteria,
            keep_messages=agent.keep_messages,
            extra_metadata={
                **(agent.metadata or {}),
                **({"label": agent.label} if agent.label is not None else {}),
                **({"icon_color": agent.icon_color} if agent.icon_color is not None else {}),
            },
            created_at=agent.created_at,
            updated_at=agent.updated_at,
            is_active=agent.is_active,
        )
        session.add(db_agent)
        return db_agent

    async def create_agent(self, agent: AgentConfig) -> AgentConfig:
        """Create a new agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await self.create_agent_in_session(session, agent)
                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create agent {agent.id}: {e}")
            raise

    async def get_agent(self, agent_id: str, *, session: AsyncSession | None = None) -> AgentConfig | None:
        """Get an agent by ID."""
        try:
            async with session_scope(self, session) as scoped_session:
                db_agent = await scoped_session.get(Agent, agent_id)
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent {agent_id}: {e}")
            raise

    async def get_agent_by_name(self, name: str) -> AgentConfig | None:
        """Get an agent by name."""
        try:
            async with self.async_session_factory() as session:
                agent_name = _validate_agent_name(name)
                stmt = select(Agent).where(
                    func.lower(Agent.name) == agent_name.lower(),
                    Agent.is_active,
                )
                result = await session.execute(stmt)
                db_agent = result.scalar_one_or_none()
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent by name {name}: {e}")
            raise

    async def _update_agent_in_session(
        self, session: AsyncSession, agent_id: str, updates: dict[str, Any]
    ) -> Agent | None:
        await acquire_locks(session, [agent_lock_key(agent_id)])
        db_agent = await session.get(Agent, agent_id)
        if not db_agent:
            return None
        if "name" in updates:
            agent_name = _validate_agent_name(updates["name"])
            updates["name"] = agent_name
            if agent_name.lower() != (db_agent.name or "").lower():
                await self._assert_agent_name_available(session, name=agent_name, exclude_agent_id=agent_id)
        self._apply_updates(db_agent, updates)
        db_agent.updated_at = utc_now_naive()
        return db_agent

    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> AgentConfig | None:
        """Update an agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await self._update_agent_in_session(session, agent_id, updates)
                if db_agent is None:
                    return None
                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update agent {agent_id}: {e}", exc_info=True)
            raise

    async def _replace_agent_resource_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        table: str,
        resource_column: str,
        resource_ids: list[str],
    ) -> None:
        await session.execute(
            text(
                f"UPDATE {table} SET is_active = ({resource_column} = ANY(CAST(:resource_ids AS uuid[]))), "
                "updated_at = CURRENT_TIMESTAMP WHERE agent_id = :agent_id "
                f"AND is_active IS DISTINCT FROM ({resource_column} = ANY(CAST(:resource_ids AS uuid[])))"
            ),
            {"agent_id": agent_id, "resource_ids": resource_ids},
        )
        await session.execute(
            text(
                f"INSERT INTO {table} (agent_id, {resource_column}, is_active) "
                f"SELECT :agent_id, desired.resource_id, true "
                f"FROM unnest(CAST(:resource_ids AS uuid[])) AS desired(resource_id) "
                f"ON CONFLICT (agent_id, {resource_column}) DO UPDATE SET "
                f"is_active = true, updated_at = CURRENT_TIMESTAMP WHERE NOT {table}.is_active"
            ),
            {"agent_id": agent_id, "resource_ids": resource_ids},
        )

    async def _replace_agent_artifact_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        artifact_ids: list[str],
        *,
        additive: bool = False,
        assignment_source: ToolAssignmentSource = USER_ASSIGNMENT_SOURCE,
        preserve_assignment_ids: list[str] | None = None,
    ) -> None:
        """Persist an exact artifact selection or add assignments from one owner."""
        if additive:
            await session.execute(
                text("""
                INSERT INTO agent_artifacts (
                    agent_id, artifact_id, is_active, assignment_source
                )
                SELECT CAST(:agent_id AS VARCHAR), desired.artifact_id, true,
                       CAST(:assignment_source AS VARCHAR)
                FROM unnest(CAST(:artifact_ids AS uuid[])) AS desired(artifact_id)
                ON CONFLICT (agent_id, artifact_id) DO UPDATE SET
                    is_active = true,
                    assignment_source = EXCLUDED.assignment_source,
                    updated_at = CURRENT_TIMESTAMP
                """),
                {
                    "agent_id": agent_id,
                    "artifact_ids": artifact_ids,
                    "assignment_source": assignment_source,
                },
            )
        else:
            await self._replace_agent_resource_assignments_in_session(
                session,
                agent_id,
                "agent_artifacts",
                "artifact_id",
                artifact_ids,
            )
            await session.execute(
                text("""
                    UPDATE agent_artifacts
                    SET assignment_source = :assignment_source, updated_at = CURRENT_TIMESTAMP
                    WHERE agent_id = :agent_id
                      AND assignment_source IS DISTINCT FROM :assignment_source
                      AND NOT (artifact_id = ANY(CAST(:preserve_ids AS uuid[])))
                """),
                {
                    "agent_id": agent_id,
                    "assignment_source": assignment_source,
                    "preserve_ids": preserve_assignment_ids or [],
                },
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
        guardrail_ids: list[str] | None = None,
        artifact_assignment_source: ToolAssignmentSource = USER_ASSIGNMENT_SOURCE,
        tool_approval_overrides: dict[str, bool] | None = None,
        preserve_existing_tool_sources: bool = False,
        add_artifact_ids: bool = False,
    ) -> None:
        preserve_artifact_ids: list[str] = []
        if any(ids is not None for ids in (tool_ids, kb_ids, skill_ids, artifact_ids)):
            await acquire_locks(session, [agent_lock_key(agent_id)])
            current = AgentResourceSelection(*await _current_resource_ids_in_session(session, agent_id))
            preserve_artifact_ids = current.artifact_ids
            requested = AgentResourceSelection(
                tool_ids=tool_ids if tool_ids is not None else current.tool_ids,
                kb_ids=kb_ids if kb_ids is not None else current.kb_ids,
                skill_ids=skill_ids if skill_ids is not None else current.skill_ids,
                artifact_ids=(
                    list(dict.fromkeys([*current.artifact_ids, *artifact_ids]))
                    if artifact_ids is not None and add_artifact_ids
                    else artifact_ids
                    if artifact_ids is not None
                    else current.artifact_ids
                ),
            )
            explicit_tools = (
                (
                    await session.execute(
                        text("""
                        SELECT tool_id::text FROM agent_tools
                        WHERE agent_id = :agent_id AND is_active = true
                          AND COALESCE(config->>:kb_capability_key, 'false') <> 'true'
                    """),
                        {"agent_id": agent_id, "kb_capability_key": KB_CAPABILITY_CONFIG_KEY},
                    )
                )
                .scalars()
                .all()
            )
            selected = await resolve_resource_selection_in_session(
                session,
                requested=requested,
                current=current,
                preserve_tool_ids=list(explicit_tools),
                materialize_kb_capabilities=False,
            )
            preserve_existing_tool_sources = preserve_existing_tool_sources or tool_ids is None
            tool_ids, kb_ids, skill_ids, artifact_ids = (
                selected.tool_ids,
                selected.kb_ids,
                selected.skill_ids,
                selected.artifact_ids,
            )
            preserve_artifact_ids = [
                artifact_id for artifact_id in preserve_artifact_ids if artifact_id in artifact_ids
            ]
            add_artifact_ids = False

        resources = (
            ("agent_knowledge_bases", "knowledge_base_id", kb_ids),
            ("agent_skills", "skill_id", skill_ids),
        )
        for table, column, resource_ids in resources:
            if resource_ids is not None:
                await self._replace_agent_resource_assignments_in_session(
                    session, agent_id, table, column, resource_ids
                )
        if artifact_ids is not None:
            await self._replace_agent_artifact_assignments_in_session(
                session,
                agent_id,
                artifact_ids,
                additive=add_artifact_ids,
                assignment_source=artifact_assignment_source,
                preserve_assignment_ids=preserve_artifact_ids,
            )
        if guardrail_ids is not None:
            await self._replace_agent_guardrail_assignments_in_session(
                session,
                agent_id,
                guardrail_ids,
            )
        if tool_ids is not None:
            skipped_unselected_tool_names: tuple[str, ...] = ()
            if kb_ids is not None:
                from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES

                skipped_unselected_tool_names = KB_CAPABILITY_TOOL_NAMES
            await self._replace_agent_tool_assignments_in_session(
                session,
                agent_id,
                tool_ids,
                preserve_existing_sources=preserve_existing_tool_sources,
                skipped_unselected_tool_names=skipped_unselected_tool_names,
            )
        if kb_ids is not None:
            from framework.knowledge.kb_capabilities import sync_knowledge_base_capability_assignments

            if not kb_ids:
                # A retained tool now belongs to the explicit selection or another resource,
                # so KB convergence must not delete it with the last KB assignment.
                await session.execute(
                    text("""
                        UPDATE agent_tools SET assignment_source = :user_source,
                            config = config - CAST(:kb_marker AS text)
                        WHERE agent_id = :agent_id AND is_active = true
                          AND tool_id = ANY(CAST(:tool_ids AS uuid[]))
                          AND assignment_source = :system_source
                          AND config ->> CAST(:kb_marker AS text) = 'true'
                    """),
                    {
                        "agent_id": agent_id,
                        "tool_ids": tool_ids,
                        "kb_marker": KB_CAPABILITY_CONFIG_KEY,
                        "user_source": USER_ASSIGNMENT_SOURCE,
                        "system_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                    },
                )
            await sync_knowledge_base_capability_assignments(self, agent_ids=[agent_id], session=session)
        if tool_approval_overrides:
            result = await session.execute(
                text("""
                    UPDATE agent_tools AS assignment
                    SET config = jsonb_set(
                            COALESCE(assignment.config, '{}'::jsonb),
                            '{require_approval}',
                            requested.value,
                            true
                        ),
                        updated_at = CURRENT_TIMESTAMP
                    FROM jsonb_each(CAST(:overrides AS jsonb)) AS requested
                    WHERE assignment.agent_id = :agent_id
                      AND assignment.tool_id = CAST(requested.key AS uuid)
                      AND assignment.is_active = true
                    RETURNING assignment.tool_id::text
                """),
                {"agent_id": agent_id, "overrides": json.dumps(tool_approval_overrides)},
            )
            updated_ids = set(result.scalars().all())
            missing = [tool_id for tool_id in tool_approval_overrides if tool_id not in updated_ids]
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
        guardrail_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        preserve_existing_tool_sources: bool = False,
    ) -> AgentConfig | None:
        db_agent = (
            await self._update_agent_in_session(session, agent_id, updates)
            if updates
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
            guardrail_ids=guardrail_ids,
            tool_approval_overrides=tool_approval_overrides,
            preserve_existing_tool_sources=preserve_existing_tool_sources,
        )
        return self._agent_to_data(db_agent)

    async def update_agent_configuration(
        self,
        agent_id: str,
        updates: dict[str, Any],
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        guardrail_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        preserve_existing_tool_sources: bool = False,
    ) -> AgentConfig | None:
        """Persist one exact agent configuration snapshot atomically."""
        try:
            async with self.async_session_factory() as session:
                updated = await self.update_agent_configuration_in_session(
                    session,
                    agent_id,
                    updates,
                    tool_ids=tool_ids,
                    kb_ids=kb_ids,
                    skill_ids=skill_ids,
                    artifact_ids=artifact_ids,
                    guardrail_ids=guardrail_ids,
                    tool_approval_overrides=tool_approval_overrides,
                    preserve_existing_tool_sources=preserve_existing_tool_sources,
                )
                if updated is None:
                    return None
                await session.commit()
                return updated
        except SQLAlchemyError as e:
            logger.error(f"Failed to update agent configuration for {agent_id}: {e}", exc_info=True)
            raise

    async def list_agents(
        self, limit: int | None = 50, offset: int = 0, active_only: bool = True, *, session: AsyncSession | None = None
    ) -> list[AgentConfig]:
        """List agents with pagination."""
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.is_active)

                stmt = stmt.order_by(desc(Agent.updated_at))
                if limit is not None:
                    stmt = stmt.limit(limit).offset(offset)
                result = await scoped_session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list agents: {e}")
            raise

    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        try:
            async with self.async_session_factory() as session:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                row = await session.get(Agent, agent_id)
                if not row:
                    return False
                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete agent {agent_id}: {e}")
            raise

    async def upsert_agent(
        self,
        agent_data: dict[str, Any],
        *,
        clear_none_keys: set[str] | None = None,
    ) -> AgentConfig:
        """
        Insert or update an agent based on agent_id or name.

        If agent_id is provided and exists, updates that agent.
        If name is provided and exists, updates that agent.
        Otherwise, creates a new agent.

        Args:
            agent_data: Dictionary with agent fields. Must include either 'agent_id' or 'name'.
            clear_none_keys: Field keys whose explicit ``None`` values should clear existing DB values.

        Returns:
            The created or updated AgentConfig.
        """
        if clear_none_keys is not None and (
            not isinstance(clear_none_keys, set) or any(not isinstance(key, str) for key in clear_none_keys)
        ):
            raise TypeError("clear_none_keys must be a set[str] when provided")

        try:
            async with self.async_session_factory() as session:
                db_agent = None

                # Try to find existing agent by ID first, then by name
                if agent_data.get("agent_id"):
                    db_agent = await session.get(Agent, agent_data["agent_id"])

                if not db_agent and agent_data.get("name"):
                    agent_name = _validate_agent_name(agent_data["name"])
                    stmt = select(Agent).where(func.lower(Agent.name) == agent_name.lower())
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()

                now = utc_now_naive()

                if db_agent:
                    await acquire_locks(session, [agent_lock_key(str(db_agent.id))])
                    requested_name = agent_data.get("name")
                    if requested_name is not None:
                        agent_name = _validate_agent_name(requested_name)
                        agent_data["name"] = agent_name
                        if agent_name.lower() != (db_agent.name or "").lower():
                            await self._assert_agent_name_available(
                                session,
                                name=agent_name,
                                exclude_agent_id=str(db_agent.id),
                            )

                    # Update existing agent
                    self._apply_updates(
                        db_agent,
                        agent_data,
                        skip_keys={"agent_id", "created_at"},
                        skip_none=True,
                        allow_none_keys=clear_none_keys,
                    )
                    db_agent.updated_at = now
                    logger.debug(f"Updated agent '{db_agent.name}' (ID: {db_agent.id})")
                else:
                    # Create new agent

                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    await acquire_locks(session, [agent_lock_key(str(agent_id))])
                    agent_name = _validate_agent_name(agent_data.get("name"))
                    await self._assert_agent_name_available(session, name=agent_name)

                    db_agent = Agent(
                        id=agent_id,
                        name=agent_name,
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        icon_type=agent_data.get("icon_type", "heroicon"),
                        created_by_user_id=agent_data.get("created_by_user_id"),  # Auth0 user ID string
                        is_system_agent=agent_data.get("is_system_agent", True),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config", DEFAULT_AGENT_LLM_CONFIG.copy()),
                        additional_context=agent_data.get("additional_context"),
                        max_turns=agent_data.get("max_turns", DEFAULT_MAX_TURNS),
                        voice=agent_data.get("voice", "default"),
                        style=agent_data.get("style", "default"),
                        verbosity=agent_data.get("verbosity", "medium"),
                        prompt_chips=agent_data.get("prompt_chips"),
                        enable_reflection=agent_data.get("enable_reflection", False),
                        max_reflection_attempts=agent_data.get(
                            "max_reflection_attempts", DEFAULT_MAX_REFLECTION_ATTEMPTS
                        ),
                        reflection_model=agent_data.get("reflection_model"),
                        reflection_criteria=agent_data.get("reflection_criteria"),
                        keep_messages=agent_data.get("keep_messages", 5),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        is_active=agent_data.get("is_active", True),
                    )
                    session.add(db_agent)
                    logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.id})")

                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert agent: {e}")
            raise

    async def count_agents(self) -> int:
        """Return the total number of agents."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(select(func.count(Agent.id)))
                return result.scalar_one()
        except SQLAlchemyError as e:
            logger.error(f"Failed to count agents: {e}")
            raise

    async def assign_tool_to_agent(
        self,
        agent_id: str,
        tool_id: str,
        config: dict[str, Any] | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Persist a user-owned active tool assignment.

        Acquires the same transaction-scoped advisory lock that
        ``ToolService.delete_tool`` uses. Without it, a concurrent
        unregister could pass its `count_active_assignments == 0` check
        between this insert and its cascade `UPDATE agent_tools`,
        silently wiping the row this insert just created.
        """

        try:
            if session is not None:
                return await self._assign_tool_to_agent_in_session(session, agent_id, tool_id, config)

            async with self.async_session_factory() as owned_session:
                result = await self._assign_tool_to_agent_in_session(owned_session, agent_id, tool_id, config)
                await owned_session.commit()
                return result
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign tool '{tool_id}' to agent {agent_id}: {e}")
            raise

    async def _assign_tool_to_agent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        tool_id: str,
        config: dict[str, Any] | None,
    ) -> bool:
        await acquire_locks(session, [agent_lock_key(agent_id), tool_lock_key(tool_id)])
        # Insert empty config for new links, but preserve existing per-agent overrides
        # when callers are only re-asserting that a tool should be assigned.
        config_json = json.dumps(config if config is not None else {})
        preserve_existing_config = config is None
        result = await session.execute(
            text("""
                INSERT INTO agent_tools (
                    agent_id, tool_id, config, is_active, assignment_source
                )
                SELECT
                    a.id,
                    t.id,
                    CAST(:config AS jsonb),
                    true,
                    :assignment_source
                FROM agents a
                JOIN tools t ON t.id = CAST(:tool_id AS uuid) AND t.is_active = true
                WHERE a.id = :agent_id AND a.is_active = true
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    config = CASE
                        WHEN :preserve_existing_config
                        THEN COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason'
                        ELSE CAST(:config AS jsonb)
                    END,
                    is_active = true,
                    assignment_source = :assignment_source,
                    updated_at = CURRENT_TIMESTAMP
                RETURNING tool_id
            """),
            {
                "agent_id": agent_id,
                "tool_id": tool_id,
                "config": config_json,
                "preserve_existing_config": preserve_existing_config,
                "assignment_source": USER_ASSIGNMENT_SOURCE,
            },
        )
        if result.scalar_one_or_none() is None:
            raise ValueError(f"Cannot assign tool '{tool_id}' to agent '{agent_id}': active tool or agent not found")
        current = await _current_resource_ids_in_session(session, agent_id)
        await self.replace_agent_assignments_in_session(
            session, agent_id, tool_ids=current[0], preserve_existing_tool_sources=True
        )
        logger.debug(f"Assigned tool '{tool_id}' to agent {agent_id}")
        return True

    async def unassign_tool_from_agent(self, agent_id: str, tool_id: str) -> bool:
        """Persist a user-owned inactive tool assignment."""
        try:
            async with self.async_session_factory() as session:
                await acquire_locks(
                    session,
                    [agent_lock_key(agent_id), tool_lock_key(tool_id)],
                )
                current = await _current_resource_ids_in_session(session, agent_id)
                await self.replace_agent_assignments_in_session(
                    session,
                    agent_id,
                    tool_ids=[resource_id for resource_id in current[0] if resource_id != tool_id],
                    preserve_existing_tool_sources=True,
                )
                result = await session.execute(
                    text("""
                        INSERT INTO agent_tools (
                            agent_id, tool_id, config, is_active, assignment_source
                        )
                        SELECT
                            a.id,
                            t.id,
                            '{}'::jsonb,
                            false,
                            :assignment_source
                        FROM agents a
                        JOIN tools t ON t.id = CAST(:tool_id AS uuid)
                        WHERE a.id = :agent_id AND a.is_active = true
                        ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                            config = COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason',
                            is_active = false,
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
                await session.commit()
                logger.debug(f"Unassigned tool '{tool_id}' from agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign tool '{tool_id}' from agent {agent_id}: {e}")
            raise

    async def _replace_agent_tool_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        tool_ids: list[str],
        *,
        preserve_existing_sources: bool = False,
        skipped_unselected_tool_names: tuple[str, ...] = (),
    ) -> None:
        desired_ids = list(tool_ids)
        seen_ids: set[str] = set()
        for index, tool_id in enumerate(desired_ids):
            try:
                canonical_id = str(uuid.UUID(tool_id))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"tool_ids[{index}] must be a canonical UUID string") from exc
            if tool_id != canonical_id:
                raise ValueError(f"tool_ids[{index}] must use canonical UUID form")
            if tool_id in seen_ids:
                raise ValueError(f"Duplicate tool id at index {index}: {tool_id}")
            seen_ids.add(tool_id)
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
                          t.is_active = true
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
                raise ValueError(f"Tool ids not found or inactive: {', '.join(missing_ids)}")

        agent_result = await session.execute(
            text("SELECT id FROM agents WHERE id = :agent_id AND is_active = true"),
            {"agent_id": agent_id},
        )
        if agent_result.scalar_one_or_none() is None:
            raise ValueError(f"Active agent '{agent_id}' not found")

        if preserve_existing_sources:
            # Cascade removed dependencies without creating tombstones for unrelated
            # catalog tools. Retained rows keep their original assignment ownership.
            await session.execute(
                text("""
                    UPDATE agent_tools at
                    SET is_active = false, assignment_source = :assignment_source,
                        updated_at = CURRENT_TIMESTAMP
                    FROM tools t
                    WHERE at.agent_id = :agent_id AND at.tool_id = t.id AND at.is_active = true
                      AND NOT (at.tool_id = ANY(CAST(:tool_ids AS uuid[])))
                      AND NOT (
                          t.name = ANY(CAST(:skipped_unselected_tool_names AS text[]))
                          AND at.assignment_source = :system_assignment_source
                          AND COALESCE(at.config ->> CAST(:kb_capability_config_key AS text), 'false') = 'true'
                      )
                """),
                {
                    "agent_id": agent_id,
                    "tool_ids": desired_ids,
                    "assignment_source": USER_ASSIGNMENT_SOURCE,
                    "skipped_unselected_tool_names": list(skipped_unselected_tool_names),
                    "system_assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                    "kb_capability_config_key": KB_CAPABILITY_CONFIG_KEY,
                },
            )
            await session.execute(
                text("""
                    INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                    SELECT :agent_id, t.id, '{}'::jsonb, true, :assignment_source
                    FROM tools t
                    WHERE t.id = ANY(CAST(:tool_ids AS uuid[]))
                    ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                        config = COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason',
                        is_active = true,
                        assignment_source = agent_tools.assignment_source,
                        updated_at = CURRENT_TIMESTAMP
                """),
                {
                    "agent_id": agent_id,
                    "tool_ids": desired_ids,
                    "assignment_source": USER_ASSIGNMENT_SOURCE,
                },
            )
        else:
            # Exact, user-owned snapshot: every active catalog tool (plus any tool the
            # agent already has a row for, so assigned-but-disabled tools survive the
            # round-trip) is set active iff it is in the desired selection.
            # Explicit casts keep asyncpg's parameter type consistent across the SELECT and JOIN.
            # KB convergence owns absent/marked defaults, never explicit user rows.
            await session.execute(
                text("""
                    INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                    SELECT CAST(:agent_id AS text), t.id, '{}'::jsonb,
                           t.id = ANY(CAST(:tool_ids AS uuid[])), :assignment_source
                    FROM tools t
                    LEFT JOIN agent_tools existing
                      ON existing.agent_id = CAST(:agent_id AS text) AND existing.tool_id = t.id
                    WHERE (t.is_active = true OR existing.tool_id IS NOT NULL) AND (
                          t.id = ANY(CAST(:tool_ids AS uuid[]))
                          OR NOT (
                              t.name = ANY(CAST(:skipped_unselected_tool_names AS text[]))
                              AND (
                                  existing.tool_id IS NULL
                                  OR (
                                      existing.assignment_source = :system_assignment_source
                                      AND COALESCE(existing.config ->>
                                          CAST(:kb_capability_config_key AS text), 'false') = 'true'
                                  )
                              )
                          )
                    )
                    ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                        config = COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason',
                        is_active = EXCLUDED.is_active,
                        assignment_source = CASE
                            WHEN EXCLUDED.is_active
                             AND COALESCE(agent_tools.config, '{}'::jsonb)
                                     ->> CAST(:kb_capability_config_key AS text) = 'true'
                            THEN agent_tools.assignment_source
                            ELSE EXCLUDED.assignment_source
                        END,
                        updated_at = CURRENT_TIMESTAMP
                """),
                {
                    "agent_id": agent_id,
                    "tool_ids": desired_ids,
                    "assignment_source": USER_ASSIGNMENT_SOURCE,
                    "kb_capability_config_key": KB_CAPABILITY_CONFIG_KEY,
                    "system_assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                    "skipped_unselected_tool_names": list(skipped_unselected_tool_names),
                },
            )

    async def replace_agent_tool_assignments(self, agent_id: str, tool_ids: list[str]) -> None:
        """Replace an agent's selection with an exact, user-owned catalog snapshot."""
        try:
            async with self.async_session_factory() as session:
                await self._replace_agent_tool_assignments_in_session(session, agent_id, tool_ids)
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to replace tool assignments for agent {agent_id}: {e}")
            raise

    async def get_agent_tool_configs(self, agent_id: str) -> dict[str, dict[str, Any]]:
        """Get config for all tools assigned to an agent. Returns {tool_name: config_dict}."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "SELECT tools.name, agent_tools.config FROM agent_tools "
                        "JOIN tools ON tools.id = agent_tools.tool_id "
                        "WHERE agent_tools.agent_id = :agent_id AND agent_tools.is_active = true"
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
            logger.error(f"Failed to get tool configs for agent {agent_id}: {e}")
            raise

    async def update_agent_tool_config(self, agent_id: str, tool_id: str, config_patch: dict[str, Any]) -> bool:
        """Merge a config patch into the agent_tools.config JSONB column."""
        try:
            async with self.async_session_factory() as session:
                await acquire_locks(
                    session,
                    [agent_lock_key(agent_id), tool_lock_key(tool_id)],
                )
                patch_json = json.dumps(config_patch)
                result = await session.execute(
                    text("""
                        UPDATE agent_tools
                        SET config = COALESCE(config, '{}'::jsonb) || CAST(:patch AS jsonb),
                            assignment_source = :assignment_source,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE agent_id = :agent_id AND tool_id = CAST(:tool_id AS uuid)
                    """),
                    {
                        "agent_id": agent_id,
                        "tool_id": tool_id,
                        "patch": patch_json,
                        "assignment_source": USER_ASSIGNMENT_SOURCE,
                    },
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to update config for tool '{tool_id}' on agent {agent_id}: {e}")
            raise

    async def assign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._assign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

    async def unassign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._unassign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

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

    async def assign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def assign_skill_if_absent(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource_if_absent("agent_skills", "skill_id", agent_id, skill_id)

    async def assign_default_resources_if_absent(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
    ) -> tuple[int, int]:
        """Seed skill and artifact defaults with bounded session and query use."""
        if not skill_assignments and not artifact_assignments:
            return 0, 0

        async with self.async_session_factory() as session:
            inserted_skills = 0
            inserted_artifacts = 0
            if skill_assignments:
                result = await session.execute(
                    text(
                        "INSERT INTO agent_skills (agent_id, skill_id, is_active) "
                        "SELECT CAST(binding.agent_id AS uuid), CAST(binding.resource_id AS uuid), true "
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
                        "INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source) "
                        "SELECT CAST(binding.agent_id AS uuid), CAST(binding.resource_id AS uuid), true, "
                        ":assignment_source "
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

            await session.commit()
            return inserted_skills, inserted_artifacts

    async def unassign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._unassign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def get_skills(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_skills", "skill_id", agent_id)

    async def get_skills_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_skills", "skill_id", agent_ids, session=session)

    async def assign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource(
            "agent_artifacts",
            "artifact_id",
            agent_id,
            artifact_id,
            assignment_source=USER_ASSIGNMENT_SOURCE,
        )

    async def assign_artifact_if_absent(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource_if_absent(
            "agent_artifacts",
            "artifact_id",
            agent_id,
            artifact_id,
            assignment_source=SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        )

    async def unassign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._unassign_resource(
            "agent_artifacts",
            "artifact_id",
            agent_id,
            artifact_id,
            assignment_source=USER_ASSIGNMENT_SOURCE,
        )

    async def get_artifacts(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_artifacts", "artifact_id", agent_id)

    async def get_artifacts_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids("agent_artifacts", "artifact_id", agent_ids, session=session)

    async def get_guardrails(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_guardrails", "guardrail_slug", agent_id)

    async def get_guardrails_by_agent_ids(
        self, agent_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        return await self._get_resource_ids_by_agent_ids(
            "agent_guardrails",
            "guardrail_slug",
            agent_ids,
            session=session,
        )

    async def validate_guardrail_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_ids: list[str],
    ) -> None:
        """Validate selected guardrails while locking their catalog rows.

        The request-level validation can race a catalog visibility change. The
        write transaction is the authority for whether a new assignment is
        still allowed; an existing active instance remains assignable when its
        catalog row is hidden.
        """
        if not guardrail_ids:
            return
        result = await session.execute(
            text(
                """
                SELECT g.id::text AS id, (g.enabled AND g.available_in_catalog) AS available_in_catalog,
                       EXISTS (
                           SELECT 1
                           FROM agent_guardrails existing
                           WHERE existing.agent_id = :agent_id
                             AND existing.guardrail_id = g.id
                             AND existing.is_active = true
                       ) AS already_assigned
                FROM guardrails g
                WHERE g.id = ANY(CAST(:guardrail_ids AS uuid[]))
                  AND g.is_active = true
                ORDER BY g.id
                FOR UPDATE OF g
                """
            ),
            {"agent_id": agent_id, "guardrail_ids": guardrail_ids},
        )
        rows = {row.id: row for row in result.fetchall()}
        missing = [guardrail_id for guardrail_id in guardrail_ids if guardrail_id not in rows]
        if missing:
            raise ValueError(f"Guardrail ids not found or inactive: {', '.join(missing)}")
        unavailable = [
            guardrail_id
            for guardrail_id in guardrail_ids
            if not rows[guardrail_id].available_in_catalog and not rows[guardrail_id].already_assigned
        ]
        if unavailable:
            raise ValueError(
                "Guardrail ids unavailable in the catalog and not already assigned: " + ", ".join(unavailable)
            )

    @staticmethod
    def _invalidate_guardrail_plan_cache_after_commit(session: AsyncSession) -> None:
        """Bust the guardrail plan cache when ``session``'s transaction commits.

        Every ``agent_guardrails`` writer routes through here, and none of them
        invalidates at write time: a concurrent turn would repopulate the cache
        from pre-commit state and then hold that stale entry for the full TTL.
        Deferring to ``after_commit`` keeps the bust exact, and a rollback
        correctly leaves the cache alone.

        Two attributes are parked on the sync session, and they are separate on
        purpose:

        - ``_guardrail_cache_bust_listening`` records that the listener pair is
          attached. It is never cleared, because the listeners are never
          removed — subsequent writes on the same session reuse them.
        - ``_guardrail_cache_bust_tenant`` is the pending write's tenant, and
          both listeners clear it. A rollback therefore disarms the pending
          bust instead of leaving it to fire on this session's *next*
          transaction against a tenant it never wrote.

        The tenant is captured at arm time because the events run on the sync
        greenlet, where the ContextVar is not guaranteed to still hold it.
        """
        tenant = current_guardrail_cache_tenant()
        if not tenant:
            # Reads without a tenant in context bypass the cache entirely, so
            # this write cannot have left a stale entry behind.
            return
        sync_session = session.sync_session
        setattr(sync_session, _GUARDRAIL_BUST_TENANT_ATTR, tenant)
        if getattr(sync_session, _GUARDRAIL_BUST_LISTENING_ATTR, False):
            return
        setattr(sync_session, _GUARDRAIL_BUST_LISTENING_ATTR, True)

        def _take_pending_tenant() -> str | None:
            pending = getattr(sync_session, _GUARDRAIL_BUST_TENANT_ATTR, None)
            setattr(sync_session, _GUARDRAIL_BUST_TENANT_ATTR, None)
            return pending

        @event.listens_for(sync_session, "after_commit")
        def _bust(_session: Any) -> None:
            pending = _take_pending_tenant()
            if pending is not None:
                invalidate_agent_guardrail_cache(pending)

        @event.listens_for(sync_session, "after_soft_rollback")
        def _disarm(_session: Any, _previous_transaction: Any) -> None:
            _take_pending_tenant()

    async def _replace_agent_guardrail_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_ids: list[str],
    ) -> None:
        await self.validate_guardrail_assignments_in_session(session, agent_id, guardrail_ids)
        await self.assign_guardrails_if_absent_in_session(
            session, [agent_id], guardrail_ids, assignment_source=USER_ASSIGNMENT_SOURCE
        )

        await session.execute(
            text(
                """
                UPDATE agent_guardrails
                SET is_active = (guardrail_id = ANY(CAST(:guardrail_ids AS uuid[]))),
                    assignment_source = :assignment_source,
                    updated_at = CURRENT_TIMESTAMP
                WHERE agent_id = :agent_id
                """
            ),
            {
                "agent_id": agent_id,
                "guardrail_ids": guardrail_ids,
                "assignment_source": USER_ASSIGNMENT_SOURCE,
            },
        )

    async def assign_guardrail_if_absent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        guardrail_id: str,
        *,
        is_active: bool = True,
        assignment_source: str = SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    ) -> None:
        await self.assign_guardrails_if_absent_in_session(
            session, [agent_id], [guardrail_id], is_active=is_active, assignment_source=assignment_source
        )

    async def assign_guardrails_if_absent_in_session(
        self,
        session: AsyncSession,
        agent_ids: list[str],
        guardrail_ids: list[str],
        *,
        is_active: bool = True,
        assignment_source: str = SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    ) -> None:
        """Snapshot a bounded batch of default bindings without changing opt-outs."""
        if not agent_ids or not guardrail_ids:
            return
        self._invalidate_guardrail_plan_cache_after_commit(session)
        await session.execute(
            text(
                """
                INSERT INTO agent_guardrails (
                    agent_id, guardrail_id, instance_id, guardrail_slug, label, description,
                    stage, execution_mode, evaluator_type, policy, model, allowed_models,
                    config, replacement_message, cadence, is_active, assignment_source,
                    created_by_user_id, updated_by_user_id
                )
                SELECT
                    a.agent_id, g.id, gen_random_uuid(), g.slug, g.label, g.description,
                    g.stage, g.execution_mode, g.evaluator_type, g.policy, g.model,
                    g.allowed_models, g.config, g.replacement_message, g.cadence,
                    :is_active, :assignment_source, NULL, NULL
                FROM guardrails g CROSS JOIN unnest(CAST(:agent_ids AS text[])) a(agent_id)
                WHERE g.id = ANY(CAST(:guardrail_ids AS uuid[])) AND g.is_active = true
                ON CONFLICT (agent_id, guardrail_id) DO NOTHING
                """
            ),
            {
                "agent_ids": sorted(set(agent_ids)),
                "guardrail_ids": sorted(set(guardrail_ids)),
                "is_active": is_active,
                "assignment_source": assignment_source,
            },
        )

    async def assign_guardrail(
        self,
        agent_id: str,
        guardrail_id: str,
        *,
        assigned_by: str | None = None,
    ) -> bool:
        """Activate a guardrail assignment, snapshotting only on first insert."""
        try:
            async with self.async_session_factory() as session:
                self._invalidate_guardrail_plan_cache_after_commit(session)
                result = await session.execute(
                    text(
                        """
                        INSERT INTO agent_guardrails (
                            agent_id, guardrail_id, instance_id, guardrail_slug, label, description,
                            stage, execution_mode, evaluator_type, policy, model, allowed_models,
                            config, replacement_message, cadence, is_active, assignment_source,
                            created_by_user_id, updated_by_user_id
                        )
                        SELECT
                            CAST(:agent_id AS varchar(255)), g.id, gen_random_uuid(), g.slug, g.label, g.description,
                            g.stage, g.execution_mode, g.evaluator_type, g.policy, g.model,
                            g.allowed_models, g.config, g.replacement_message, g.cadence,
                            true, CAST(:assignment_source AS varchar(32)),
                            CAST(:assigned_by AS varchar(255)), CAST(:assigned_by AS varchar(255))
                        FROM guardrails g
                        WHERE g.id = CAST(:guardrail_id AS uuid)
                          AND g.is_active = true
                          AND (
                              (g.enabled = true AND g.available_in_catalog = true)
                              OR EXISTS (
                                  SELECT 1
                                  FROM agent_guardrails existing
                                  WHERE existing.agent_id = CAST(:agent_id AS varchar(255))
                                    AND existing.guardrail_id = g.id
                                    AND existing.is_active = true
                              )
                          )
                        ON CONFLICT (agent_id, guardrail_id) DO UPDATE SET
                            is_active = true,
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
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign guardrail_id={guardrail_id!r} to agent {agent_id}: {e}")
            raise

    async def unassign_guardrail(self, agent_id: str, guardrail_slug: str) -> bool:
        """Deactivate an ACTIVE guardrail binding; return whether one was deactivated.

        Requires ``is_active = true`` so detaching an already-inactive or
        never-assigned binding returns ``False`` — the endpoint maps that to 404,
        matching the documented contract. Scoped to guardrails rather than the
        shared ``_unassign_resource`` (which matches rows regardless of
        ``is_active``) so skills/artifacts/KB detach behavior is unchanged.
        """
        try:
            async with self.async_session_factory() as session:
                self._invalidate_guardrail_plan_cache_after_commit(session)
                result = await session.execute(
                    text(
                        "UPDATE agent_guardrails "
                        "SET is_active = false, assignment_source = :assignment_source, "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE agent_id = :agent_id AND guardrail_slug = :guardrail_slug "
                        "AND is_active = true"
                    ),
                    {
                        "agent_id": agent_id,
                        "guardrail_slug": guardrail_slug,
                        "assignment_source": USER_ASSIGNMENT_SOURCE,
                    },
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign guardrail {guardrail_slug!r} from agent {agent_id}: {e}")
            raise

    async def list_active_agent_guardrails(self, agent_id: str) -> list[dict[str, Any]]:
        """Active, agent-owned guardrail instances for runtime enforcement."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "SELECT a.guardrail_slug AS id, a.guardrail_slug AS slug, a.stage, a.execution_mode, "
                        "a.evaluator_type, a.policy, a.model, a.config, a.replacement_message, a.cadence, "
                        "COALESCE(g.enabled, true) AS tenant_enabled "
                        "FROM agent_guardrails a LEFT JOIN guardrails g ON g.slug = a.guardrail_slug "
                        "WHERE a.agent_id = :agent_id AND a.is_active = true "
                        "ORDER BY a.guardrail_slug"
                    ),
                    {"agent_id": agent_id},
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list active guardrails for agent {agent_id}: {e}")
            raise

    async def list_assigned_agent_guardrail_slugs(self, agent_id: str) -> list[str]:
        """Guardrail slugs assigned to an agent."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "SELECT guardrail_slug FROM agent_guardrails "
                        "WHERE agent_id = :agent_id AND is_active = true ORDER BY guardrail_slug"
                    ),
                    {"agent_id": agent_id},
                )
                slugs: list[str] = []
                for row in result.fetchall():
                    slug = row[0]
                    if not isinstance(slug, str) or not slug or slug != slug.strip():
                        raise ValueError("Assigned guardrail rows must contain exact non-empty slugs")
                    slugs.append(slug)
                return slugs
        except SQLAlchemyError as e:
            logger.error(f"Failed to list assigned guardrails for agent {agent_id}: {e}")
            raise

    async def list_agent_guardrail_instances(self, agent_id: str) -> list[dict[str, Any]]:
        """Return active, agent-owned guardrail instance rows for the settings UI."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"""
                        SELECT {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                        FROM agent_guardrails
                        WHERE agent_id = :agent_id AND is_active = true
                        ORDER BY guardrail_slug
                        """
                    ),
                    {"agent_id": agent_id},
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list guardrail instances for agent {agent_id}: {e}")
            raise

    async def get_agent_guardrail_instance(self, agent_id: str, guardrail_slug: str) -> dict[str, Any] | None:
        """Return one active, agent-owned guardrail instance by its stable slug."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"""
                        SELECT {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                        FROM agent_guardrails
                        WHERE agent_id = :agent_id AND guardrail_slug = :guardrail_slug AND is_active = true
                        """
                    ),
                    {"agent_id": agent_id, "guardrail_slug": guardrail_slug},
                )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get guardrail instance {guardrail_slug!r} for agent {agent_id}: {e}")
            raise

    async def update_agent_guardrail_instance(
        self,
        agent_id: str,
        guardrail_slug: str,
        *,
        policy: str | None,
        model: str | None,
        config: dict[str, object],
        replacement_message: str,
        cadence: str,
        updated_by: str,
    ) -> dict[str, Any] | None:
        """Update editable fields on an agent-owned guardrail instance."""
        try:
            async with self.async_session_factory() as session:
                self._invalidate_guardrail_plan_cache_after_commit(session)
                result = await session.execute(
                    text(
                        f"""
                        UPDATE agent_guardrails
                        SET policy = CAST(:policy AS text),
                            model = CAST(:model AS text),
                            config = CAST(:config AS jsonb),
                            replacement_message = CAST(:replacement_message AS text),
                            cadence = CAST(:cadence AS text),
                            updated_by_user_id = :updated_by,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE agent_id = :agent_id AND guardrail_slug = :guardrail_slug AND is_active = true
                        RETURNING {_AGENT_GUARDRAIL_INSTANCE_COLUMNS}
                        """
                    ),
                    {
                        "agent_id": agent_id,
                        "guardrail_slug": guardrail_slug,
                        "policy": policy,
                        "model": model,
                        "config": json.dumps(config),
                        "replacement_message": replacement_message,
                        "cadence": cadence,
                        "updated_by": updated_by,
                    },
                )
                row = result.fetchone()
                await session.commit()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to update guardrail instance {guardrail_slug!r} for agent {agent_id}: {e}")
            raise

    async def _assign_resource(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
        *,
        assignment_source: str | None = None,
    ) -> bool:
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        source_update = ", assignment_source = EXCLUDED.assignment_source" if assignment_source is not None else ""
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active{source_column}) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true{source_value}) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO UPDATE SET "
                        f"is_active = true{source_update}, updated_at = CURRENT_TIMESTAMP"
                    ),
                    {
                        "agent_id": agent_id,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                if table == "agent_knowledge_bases":
                    from framework.knowledge.kb_capabilities import sync_knowledge_base_capability_assignments

                    await sync_knowledge_base_capability_assignments(self, agent_ids=[agent_id], session=session)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign {resource_col}={resource_id!r} to agent {agent_id}: {e}")
            raise

    async def _assign_resource_if_absent(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
        *,
        assignment_source: str | None = None,
    ) -> bool:
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active{source_column}) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true{source_value}) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO NOTHING"
                    ),
                    {
                        "agent_id": agent_id,
                        "resource_id": resource_id,
                        **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                    },
                )
                if table == "agent_knowledge_bases":
                    from framework.knowledge.kb_capabilities import sync_knowledge_base_capability_assignments

                    await sync_knowledge_base_capability_assignments(self, agent_ids=[agent_id], session=session)
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign missing {resource_col}={resource_id!r} to agent {agent_id}: {e}")
            raise

    async def _unassign_resource(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
        *,
        assignment_source: str | None = None,
    ) -> bool:
        source_update = ", assignment_source = :assignment_source" if assignment_source is not None else ""
        try:
            async with self.async_session_factory() as session:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                current = AgentResourceSelection(*await _current_resource_ids_in_session(session, agent_id))
                field = {
                    "agent_knowledge_bases": "kb_ids",
                    "agent_skills": "skill_ids",
                    "agent_artifacts": "artifact_ids",
                }[table]
                if resource_id in getattr(current, field):
                    await self.replace_agent_assignments_in_session(
                        session,
                        agent_id,
                        **{field: [item for item in getattr(current, field) if item != resource_id]},
                        preserve_existing_tool_sources=True,
                    )
                    result = await session.execute(
                        text(
                            f"SELECT is_active FROM {table} "
                            f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                        ),
                        {"agent_id": agent_id, "resource_id": resource_id},
                    )
                    if result.scalar_one():
                        raise ValueError("Resource is required by protected assignments")
                    removed = True
                else:
                    result = await session.execute(
                        text(
                            f"UPDATE {table} SET is_active = false{source_update}, updated_at = CURRENT_TIMESTAMP "
                            f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                        ),
                        {
                            "agent_id": agent_id,
                            "resource_id": resource_id,
                            **({"assignment_source": assignment_source} if assignment_source is not None else {}),
                        },
                    )
                    removed = result.rowcount > 0
                await session.commit()
                return removed
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign {resource_col}={resource_id!r} from agent {agent_id}: {e}")
            raise

    async def _get_resource_ids(self, table: str, resource_col: str, agent_id: str) -> list[str]:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"SELECT {resource_col}::text FROM {table} "
                        f"WHERE agent_id = :agent_id AND is_active = true ORDER BY {resource_col}"
                    ),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get {resource_col}s for agent {agent_id}: {e}")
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
        resources_by_agent_id = {agent_id: [] for agent_id in agent_ids}
        if not agent_ids:
            return resources_by_agent_id
        try:
            async with session_scope(self, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"SELECT agent_id, {resource_col}::text FROM {table} "
                        "WHERE agent_id = ANY(CAST(:agent_ids AS text[])) AND is_active = true "
                        f"ORDER BY agent_id, {resource_col}"
                    ),
                    {"agent_ids": agent_ids},
                )
                for agent_id, resource_id in result.fetchall():
                    resources_by_agent_id[agent_id].append(resource_id)
                return resources_by_agent_id
        except SQLAlchemyError as e:
            logger.error(f"Failed to get {resource_col}s for agents {agent_ids!r}: {e}")
            raise

    async def get_agent_names_by_kb(self, kb_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_knowledge_bases", "knowledge_base_id", kb_ids)

    async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_skills", "skill_id", skill_ids)

    async def get_agent_ids_by_skill(self, skill_ids: list[str]) -> list[str]:
        """Distinct active agent DB ids holding any of ``skill_ids``.

        Used to re-converge required tools when a skill's ``required_tools``
        change: every agent already bound to the skill must pick up any
        newly-required tool or the skill silently drops from its catalog.
        """
        if not skill_ids:
            return []
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "SELECT DISTINCT j.agent_id::text "
                        "FROM agent_skills j JOIN agents a ON a.id = j.agent_id "
                        "WHERE j.is_active = true AND a.is_active = true "
                        "AND j.skill_id = ANY(:ids)"
                    ),
                    {"ids": [uuid.UUID(sid) for sid in skill_ids]},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent ids for skills {skill_ids!r}: {e}")
            raise

    async def get_agent_names_by_artifact(self, artifact_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_artifacts", "artifact_id", artifact_ids)

    async def _get_agent_names_by_resource(
        self,
        table: str,
        resource_col: str,
        resource_ids: list[str],
    ) -> dict[str, list[str]]:
        """``{resource_id: [agent_name, ...]}`` for the given junction table.

        Joins ``<table>`` to ``agents`` and returns active bindings only,
        sorted by agent name within each resource. Every input id is keyed
        in the result (empty list when no active bindings) so callers can
        index without ``.get`` defaults.
        """
        mapping: dict[str, list[str]] = {rid: [] for rid in resource_ids}
        if not resource_ids:
            return mapping
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"SELECT j.{resource_col}::text, a.name "
                        f"FROM {table} j JOIN agents a ON a.id = j.agent_id "
                        f"WHERE j.is_active = true AND a.is_active = true "
                        f"AND j.{resource_col} = ANY(:ids) "
                        f"ORDER BY j.{resource_col}, a.name"
                    ),
                    {"ids": [uuid.UUID(rid) for rid in resource_ids]},
                )
                for resource_id, agent_name in result.all():
                    mapping[resource_id].append(agent_name)
            return mapping
        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent names for {resource_col}s {resource_ids!r}: {e}")
            raise
