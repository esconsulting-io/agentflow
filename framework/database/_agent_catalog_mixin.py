# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

import json
from typing import Any
import uuid

from sqlalchemy import and_, desc, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS
from framework.database._postgresql_helpers import _validate_agent_name
from framework.database.migration_models import Agent
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


class _AgentCatalogMixin:
    async def _assert_agent_name_available(
        self,
        session: AsyncSession,
        *,
        name: str,
        exclude_agent_id: str | None = None,
    ) -> None:
        """Enforce unique agent names (case-insensitive) within a tenant DB."""
        agent_name = _validate_agent_name(name)

        stmt = select(Agent.id).where(func.lower(Agent.name) == agent_name.lower())
        if exclude_agent_id:
            stmt = stmt.where(Agent.id != exclude_agent_id)
        stmt = stmt.limit(1)

        existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
        if existing_agent_id:
            raise ValueError(f"Agent name '{agent_name}' is already in use")

    async def create_agent(self, agent: AgentConfig) -> AgentConfig:
        """Create a new agent."""
        try:
            async with self.async_session_factory() as session:
                agent_name = _validate_agent_name(agent.name)
                if agent_name.strip().lower() == SYSTEM_USAGE_AGENT_NAME.lower():
                    # "System" is the reserved by-agent usage rollup bucket for
                    # platform work. A tenant agent with that name would absorb
                    # that platform cost into its own bar via the case-insensitive
                    # name join, so reject it. System bootstrap creates real
                    # system agents through ``upsert_agent``, not this path.
                    raise ValueError(f"Agent name '{agent_name}' is reserved")
                await self._assert_agent_name_available(session, name=agent_name)
                db_agent = Agent(
                    id=agent.id,
                    name=agent_name,
                    description=agent.description,
                    icon=agent.icon,
                    icon_type=agent.icon_type or "heroicon",
                    created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
                    is_system_agent=agent.is_system_agent,
                    tool_count=agent.tool_count,
                    sub_agent_count=agent.sub_agent_count,
                    llm_config=agent.llm_config,
                    system_prompt=agent.system_prompt,
                    custom_instructions=agent.custom_instructions,
                    additional_context=agent.additional_context,
                    max_turns=agent.max_turns,
                    voice=agent.voice,
                    style=agent.style,
                    verbosity=agent.verbosity,
                    enable_planning=agent.enable_planning,
                    enable_reflection=agent.enable_reflection,
                    max_reflection_attempts=agent.max_reflection_attempts,
                    max_conversation_messages=agent.max_conversation_messages,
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
                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create agent {agent.id}: {e}")
            raise

    async def get_agent(self, agent_id: str) -> AgentConfig | None:
        """Get an agent by ID."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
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

    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> AgentConfig | None:
        """Update an agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                if not db_agent:
                    return None

                if "name" in updates:
                    agent_name = _validate_agent_name(updates["name"])
                    updates["name"] = agent_name
                    if agent_name.lower() != (db_agent.name or "").lower():
                        await self._assert_agent_name_available(
                            session,
                            name=agent_name,
                            exclude_agent_id=agent_id,
                        )

                self._apply_updates(db_agent, updates)
                db_agent.updated_at = utc_now_naive()

                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update agent {agent_id}: {e}", exc_info=True)
            raise

    async def list_agents(self, limit: int | None = 50, offset: int = 0, active_only: bool = True) -> list[AgentConfig]:
        """List agents with pagination."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.is_active)

                stmt = stmt.order_by(desc(Agent.updated_at))
                if limit is not None:
                    stmt = stmt.limit(limit).offset(offset)
                result = await session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list agents: {e}")
            raise

    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        return await self._delete_by_id(Agent, agent_id, "agent")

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
                        tool_count=agent_data.get("tool_count", 0),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config"),
                        system_prompt=agent_data.get("system_prompt"),
                        custom_instructions=agent_data.get("custom_instructions"),
                        additional_context=agent_data.get("additional_context"),
                        max_turns=agent_data.get("max_turns", 10),
                        voice=agent_data.get("voice", "default"),
                        style=agent_data.get("style", "default"),
                        verbosity=agent_data.get("verbosity", "medium"),
                        enable_planning=agent_data.get("enable_planning", False),
                        enable_reflection=agent_data.get("enable_reflection", False),
                        max_reflection_attempts=agent_data.get(
                            "max_reflection_attempts", DEFAULT_MAX_REFLECTION_ATTEMPTS
                        ),
                        max_conversation_messages=agent_data.get("max_conversation_messages", 50),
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

    async def search_agents(self, query: str, limit: int = 20) -> list[AgentConfig]:
        """Search agents by name or description."""
        try:
            async with self.async_session_factory() as session:
                search_stmt = (
                    select(Agent)
                    .where(
                        and_(
                            Agent.is_active,
                            or_(
                                Agent.name.ilike(f"%{query}%"),
                                Agent.description.ilike(f"%{query}%"),
                            ),
                        )
                    )
                    .order_by(desc(Agent.updated_at))
                    .limit(limit)
                )

                result = await session.execute(search_stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search agents: {e}")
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

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str, config: dict[str, Any] | None = None) -> bool:
        """Assign a tool to an agent in the agent_tools junction table.

        Acquires the same transaction-scoped advisory lock that
        ``ToolService.delete_tool`` uses. Without it, a concurrent
        unregister could pass its `count_active_assignments == 0` check
        between this insert and its cascade `UPDATE agent_tools`,
        silently wiping the row this insert just created.
        """

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": f"tool:{tool_name}"},
                )
                # Insert empty config for new links, but preserve existing per-agent overrides
                # when callers are only re-asserting that a tool should be assigned.
                config_json = json.dumps(config if config is not None else {})
                preserve_existing_config = config is None
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                        VALUES (:agent_id, :tool_name, CAST(:config AS jsonb), true)
                        ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                            config = CASE
                                WHEN :preserve_existing_config THEN agent_tools.config
                                ELSE CAST(:config AS jsonb)
                            END,
                            is_active = true,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {
                        "agent_id": agent_id,
                        "tool_name": tool_name,
                        "config": config_json,
                        "preserve_existing_config": preserve_existing_config,
                    },
                )
                await session.commit()
                logger.debug(f"Assigned tool '{tool_name}' to agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign tool '{tool_name}' to agent {agent_id}: {e}")
            raise

    async def unassign_tool_from_agent(self, agent_id: str, tool_name: str) -> bool:
        """Deactivate a tool assignment, creating an explicit inactive row when needed."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                        VALUES (:agent_id, :tool_name, '{}'::jsonb, false)
                        ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                            is_active = false,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name},
                )
                await session.commit()
                logger.debug(f"Unassigned tool '{tool_name}' from agent {agent_id}")
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign tool '{tool_name}' from agent {agent_id}: {e}")
            raise

    async def get_agent_tool_names(self, agent_id: str) -> list[str]:
        """Get all tool names assigned to an agent."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT tool_name FROM agent_tools WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tools for agent {agent_id}: {e}")
            raise

    async def get_agent_tool_configs(self, agent_id: str) -> dict[str, dict[str, Any]]:
        """Get config for all tools assigned to an agent. Returns {tool_name: config_dict}."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT tool_name, config FROM agent_tools WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                configs: dict[str, dict[str, Any]] = {}
                for row in result.fetchall():
                    cfg = row[1]
                    if isinstance(cfg, str):
                        cfg = json.loads(cfg)
                    configs[row[0]] = cfg or {}
                return configs
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool configs for agent {agent_id}: {e}")
            raise

    async def update_agent_tool_config(self, agent_id: str, tool_name: str, config_patch: dict[str, Any]) -> bool:
        """Merge a config patch into the agent_tools.config JSONB column."""
        try:
            async with self.async_session_factory() as session:
                patch_json = json.dumps(config_patch)
                result = await session.execute(
                    text("""
                        UPDATE agent_tools
                        SET config = COALESCE(config, '{}'::jsonb) || CAST(:patch AS jsonb),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE agent_id = :agent_id AND tool_name = :tool_name
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name, "patch": patch_json},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to update config for tool '{tool_name}' on agent {agent_id}: {e}")
            raise

    async def assign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._assign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

    async def unassign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._unassign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_knowledge_bases", "knowledge_base_id", agent_id)

    async def assign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def assign_skill_if_absent(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource_if_absent("agent_skills", "skill_id", agent_id, skill_id)

    async def unassign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._unassign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def get_skills(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_skills", "skill_id", agent_id)

    async def assign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def assign_artifact_if_absent(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource_if_absent("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def unassign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._unassign_resource("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def get_artifacts(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_artifacts", "artifact_id", agent_id)

    async def _assign_resource(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
    ) -> bool:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO UPDATE SET "
                        f"is_active = true, updated_at = CURRENT_TIMESTAMP"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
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
    ) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO NOTHING"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign missing {resource_col}={resource_id!r} to agent {agent_id}: {e}")
            raise

    async def _unassign_resource(self, table: str, resource_col: str, agent_id: str, resource_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"UPDATE {table} SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign {resource_col}={resource_id!r} from agent {agent_id}: {e}")
            raise

    async def _get_resource_ids(self, table: str, resource_col: str, agent_id: str) -> list[str]:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(f"SELECT {resource_col}::text FROM {table} WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get {resource_col}s for agent {agent_id}: {e}")
            raise

    async def get_agent_names_by_kb(self, kb_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_knowledge_bases", "knowledge_base_id", kb_ids)

    async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_skills", "skill_id", skill_ids)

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
