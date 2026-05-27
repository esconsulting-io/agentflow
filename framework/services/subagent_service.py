"""
Sub-agent service for managing dynamic user-created sub-agents.
"""

import asyncio
from typing import Any
import uuid

from sqlalchemy import text

from config.settings import DEFAULT_TOOL_LLM_CONFIG
from framework.database.connection import get_database
from framework.llm.model_registry import normalize_llm_config
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY
from framework.services.knowledge_base_assignments import (
    reconcile_agent_knowledge_bases,
    validate_knowledge_base_ids,
)
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


class SubAgentService:
    """Service for managing sub-agents."""

    @staticmethod
    async def create_sub_agent(
        parent_agent_id: str,
        user_id: str,
        name: str,
        description: str,
        system_prompt: str | None = None,
        llm_config: dict[str, Any] | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        animation_type: str | None = None,
        enable_planning: bool = False,
        enable_reflection: bool = False,
        voice: str = "default",
        style: str = "default",
        verbosity: str = DEFAULT_SUB_AGENT_VERBOSITY,
        custom_instructions: str | None = None,
        tool_assignments: list[str] | None = None,
        knowledge_bases: list[str] | None = None,
    ) -> AgentConfig:
        """Create a new user sub-agent (dynamic, stored in tenant's database)."""
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        normalized_name = (name or "").strip()
        if not normalized_name:
            raise ValueError("Sub-agent name is required")

        agent_id = str(uuid.uuid4())
        _created_at = utc_now_naive()
        validated_kb_ids = await validate_knowledge_base_ids(db, knowledge_bases)

        metadata = {
            "tool_assignments": tool_assignments or [],
            "ui_created": True,
            "created_via": "api",
            "parent_agent_id": parent_agent_id,
        }
        if icon_color is not None:
            metadata["icon_color"] = icon_color
        if animation_type is not None:
            metadata["animation_type"] = animation_type
        agent_config = AgentConfig(
            id=agent_id,
            name=normalized_name,
            description=description,
            icon=icon or "users",
            icon_type=icon_type or "heroicon",
            icon_color=icon_color,
            created_by_user_id=user_id,
            implementation_type="user",
            tool_count=len(tool_assignments) if tool_assignments else 0,
            sub_agent_count=0,
            llm_config=normalize_llm_config(llm_config or {}, defaults=DEFAULT_TOOL_LLM_CONFIG),
            system_prompt=system_prompt,
            custom_instructions=custom_instructions,
            additional_context=None,
            max_turns=10,
            voice=voice,
            style=style,
            verbosity=verbosity,
            enable_planning=enable_planning,
            enable_reflection=enable_reflection,
            max_reflection_attempts=3,
            knowledge_bases=validated_kb_ids,
            max_conversation_messages=50,
            keep_messages=5,
            metadata=metadata,
            created_at=_created_at,
            updated_at=_created_at,
            is_active=True,
        )
        created = await db.create_agent(agent_config)

        try:
            await SubAgentService._create_agent_relationship(parent_agent_id, agent_id)

            # Assign KBs using the junction table. Sequential (not asyncio.gather)
            # so a mid-batch failure stops further writes instead of leaving an
            # arbitrary subset committed with no clear retry boundary.
            if validated_kb_ids:
                await reconcile_agent_knowledge_bases(db, agent_id, validated_kb_ids)
                logger.debug(f"Assigned {len(validated_kb_ids)} KB IDs to sub-agent '{name}'")
        except Exception:
            try:
                await db.delete_agent(agent_id)
            except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                logger.error(
                    f"Failed to clean up sub-agent '{agent_id}' after create failure: {cleanup_error}",
                    exc_info=True,
                )
            raise

        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id})")
        return created

    @staticmethod
    async def update_sub_agent(
        agent_id: str,
        updates: dict[str, Any],
        parent_agent_id: str | None = None,
    ) -> AgentConfig | None:
        """Update a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        if parent_agent_id is not None:
            await SubAgentService.require_sub_agent(parent_agent_id, agent_id)

        agent = await db.get_agent(agent_id)
        if not agent:
            return None
        if getattr(agent, "implementation_type", "user") == "system":
            raise PermissionError("Cannot edit system agents")

        updates = dict(updates)
        kb_update_requested = "knowledge_bases" in updates
        original_kb_ids: list[str] | None = None
        new_kb_ids: list[str] = []

        if kb_update_requested:
            original_kb_ids = await db.get_knowledge_bases(agent_id)
            new_kb_ids = await validate_knowledge_base_ids(db, updates.pop("knowledge_bases") or [])

        if "tool_assignments" in updates:
            # Copy to avoid mutating the fetched agent's dict in memory
            current_metadata = dict(agent.metadata) if agent.metadata else {}
            current_metadata["tool_assignments"] = updates.pop("tool_assignments")
            updates["metadata"] = current_metadata
            updates["tool_count"] = len(current_metadata["tool_assignments"])

        if "llm_config" in updates:
            llm_config = updates["llm_config"]
            if llm_config is None:
                updates.pop("llm_config")
            else:
                incoming_llm_config = normalize_llm_config(llm_config)
                updates["llm_config"] = normalize_llm_config(
                    {**agent.llm_config, **incoming_llm_config},
                    defaults=DEFAULT_TOOL_LLM_CONFIG,
                )

        if "icon_color" in updates or "animation_type" in updates:
            current_metadata = dict(updates.get("metadata") or agent.metadata or {})
            if "icon_color" in updates:
                current_metadata["icon_color"] = updates.pop("icon_color")
            if "animation_type" in updates:
                current_metadata["animation_type"] = updates.pop("animation_type")
            updates["metadata"] = current_metadata

        updates["updated_at"] = utc_now_naive()
        kb_reconciled = False
        try:
            # Handle knowledge_bases updates via junction table.
            if kb_update_requested:
                await reconcile_agent_knowledge_bases(db, agent_id, new_kb_ids)
                kb_reconciled = True
                logger.debug(f"Updated KB ID assignments for sub-agent '{agent_id}': {new_kb_ids}")

            updated = await db.update_agent(agent_id, updates)
        except Exception:
            if kb_reconciled and original_kb_ids is not None:
                try:
                    await reconcile_agent_knowledge_bases(db, agent_id, original_kb_ids)
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                    logger.error(
                        f"Failed to restore KB IDs for sub-agent '{agent_id}' after update failure: {cleanup_error}",
                        exc_info=True,
                    )
            raise

        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_sub_agent(agent_id: str, parent_agent_id: str | None = None) -> bool:
        """Delete a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        if parent_agent_id is not None:
            await SubAgentService.require_sub_agent(parent_agent_id, agent_id)

        agent = await db.get_agent(agent_id)
        if not agent:
            return False
        if getattr(agent, "implementation_type", "user") == "system":
            raise PermissionError("Cannot delete system agents")

        success = await db.delete_agent(agent_id)
        if success:
            logger.info(f"Deleted sub-agent '{agent.name}' (ID: {agent_id})")
        return success

    @staticmethod
    async def list_sub_agents(parent_agent_id: str, include_system_agents: bool = True) -> list[AgentConfig]:
        """List sub-agents assigned to a parent agent in the current tenant."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                text("SELECT child_id FROM agent_subagents WHERE parent_id = :parent_id"),
                {"parent_id": parent_agent_id},
            )
            child_ids = [str(row[0]) for row in result.fetchall()]

        loaded = await asyncio.gather(*(db.get_agent(cid) for cid in child_ids), return_exceptions=True)
        sub_agents = []
        for agent in loaded:
            if isinstance(agent, Exception) or agent is None:
                continue
            is_system = getattr(agent, "implementation_type", "user") == "system"
            if include_system_agents or not is_system:
                sub_agents.append(agent)
        return sub_agents

    @staticmethod
    async def require_sub_agent(parent_agent_id: str, child_agent_id: str) -> AgentConfig:
        """Return a child sub-agent only when it belongs to the given parent."""
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        child_agent = await db.get_agent(child_agent_id)
        if not child_agent:
            raise LookupError(f"Sub-agent '{child_agent_id}' not found")

        if not await SubAgentService.relationship_exists(parent_agent_id, child_agent_id):
            raise LookupError(f"Sub-agent '{child_agent_id}' is not assigned to parent agent '{parent_agent_id}'")

        return child_agent

    @staticmethod
    async def relationship_exists(parent_id: str, child_id: str) -> bool:
        """Return whether a parent-child relationship exists."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                text("SELECT 1 FROM agent_subagents WHERE parent_id = :parent_id AND child_id = :child_id LIMIT 1"),
                {"parent_id": parent_id, "child_id": child_id},
            )
            return result.first() is not None

    @staticmethod
    async def would_create_cycle(parent_id: str, child_id: str) -> bool:
        """Return whether adding parent -> child would create a relationship cycle."""
        if parent_id == child_id:
            return True

        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(text("SELECT parent_id, child_id FROM agent_subagents"))
            rows = result.fetchall()

        children_by_parent: dict[str, set[str]] = {}
        for row in rows:
            row_parent = str(row[0])
            row_child = str(row[1])
            children_by_parent.setdefault(row_parent, set()).add(row_child)

        to_visit = list(children_by_parent.get(child_id, set()))
        visited: set[str] = set()
        while to_visit:
            current = to_visit.pop()
            if current == parent_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            to_visit.extend(children_by_parent.get(current, set()) - visited)

        return False

    @staticmethod
    async def _create_agent_relationship(parent_id: str, child_id: str) -> None:
        """Create parent-child relationship in agent_subagents table."""
        if await SubAgentService.would_create_cycle(parent_id, child_id):
            raise ValueError("Sub-agent relationship would create a cycle")

        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id) "
                    "VALUES (:parent_id, :child_id) "
                    "ON CONFLICT (parent_id, child_id) DO NOTHING"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            await session.commit()
