"""
Sub-agent service for managing dynamic user-created sub-agents.
"""

import asyncio
from typing import Any
import uuid

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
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
        custom_instructions: str | None = None,
        tool_assignments: list[str] | None = None,
        knowledge_bases: list[str] | None = None,
    ) -> AgentConfig:
        """Create a new user sub-agent (dynamic, stored in tenant's database)."""
        db = await get_database()
        normalized_name = (name or "").strip()
        if not normalized_name:
            raise ValueError("Sub-agent name is required")

        agent_id = str(uuid.uuid4())
        _created_at = utc_now_naive()
        metadata = {
            "tool_assignments": tool_assignments or [],
            "ui_created": True,
            "created_via": "api",
            "parent_agent_id": parent_agent_id,
            "animation_type": animation_type,  # Store animation type in metadata
        }
        agent_config = AgentConfig(
            agent_id=agent_id,
            name=normalized_name,
            description=description,
            icon=icon or "users",
            icon_type=icon_type or "heroicon",
            icon_color=icon_color,
            created_by_user_id=user_id,
            implementation_type="user",
            tool_count=len(tool_assignments) if tool_assignments else 0,
            sub_agent_count=0,
            llm_config=llm_config or {},
            system_prompt=system_prompt,
            custom_instructions=custom_instructions,
            additional_context=None,
            max_turns=10,
            enable_planning=enable_planning,
            enable_reflection=enable_reflection,
            max_reflection_attempts=3,
            planning_config=None,
            reflection_config=None,
            retrieval_config=None,
            knowledge_bases=knowledge_bases or [],
            max_conversation_messages=50,
            target_conversation_messages=30,
            preserve_recent_turns=10,
            metadata=metadata,
            created_at=_created_at,
            updated_at=_created_at,
            is_active=True,
        )
        created = await db.create_agent(agent_config)
        await SubAgentService._create_agent_relationship(parent_agent_id, agent_id)

        # Assign KBs using the junction table. Sequential (not asyncio.gather)
        # so a mid-batch failure stops further writes instead of leaving an
        # arbitrary subset committed with no clear retry boundary.
        if knowledge_bases:
            for kb_id in knowledge_bases:
                await db.assign_knowledge_base(agent_id, kb_id)
            logger.debug(f"Assigned {len(knowledge_bases)} KBs to sub-agent '{name}'")

        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id})")
        return created

    @staticmethod
    async def update_sub_agent(agent_id: str, updates: dict[str, Any]) -> AgentConfig | None:
        """Update a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if not agent:
            return None
        if getattr(agent, "implementation_type", "user") == "system":
            raise PermissionError("Cannot edit system agents")

        if "tool_assignments" in updates:
            # Copy to avoid mutating the fetched agent's dict in memory
            current_metadata = dict(agent.metadata) if agent.metadata else {}
            current_metadata["tool_assignments"] = updates.pop("tool_assignments")
            updates["metadata"] = current_metadata
            updates["tool_count"] = len(current_metadata["tool_assignments"])

        # Handle knowledge_bases updates via junction table
        if "knowledge_bases" in updates:
            new_kb_ids = updates.pop("knowledge_bases") or []
            new_kb_set = set(new_kb_ids)
            current_kb_ids = await db.get_knowledge_bases(agent_id)
            current_kb_set = set(current_kb_ids)

            to_remove = current_kb_set - new_kb_set
            to_add = new_kb_set - current_kb_set

            # Sequential (not asyncio.gather) so a mid-batch failure stops
            # further writes. Removals first so we never double-assign on
            # partial failure.
            for kb_id in to_remove:
                await db.unassign_knowledge_base(agent_id, kb_id)
            for kb_id in to_add:
                await db.assign_knowledge_base(agent_id, kb_id)

            logger.debug(f"Updated KB assignments for sub-agent '{agent_id}': {new_kb_ids}")

        updates["updated_at"] = utc_now_naive()
        updated = await db.update_agent(agent_id, updates)
        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_sub_agent(agent_id: str) -> bool:
        """Delete a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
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
        """List sub-agents for a parent agent (all agents in tenant's database are accessible)."""
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                from sqlalchemy import text

                result = await session.execute(
                    text("SELECT child_id FROM agent_subagents WHERE parent_id = :parent_id"),
                    {"parent_id": parent_agent_id},
                )
                child_ids = [str(row[0]) for row in result.fetchall()]
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Could not load agent subagents: {e}")
            child_ids = []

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
    async def _create_agent_relationship(parent_id: str, child_id: str) -> None:
        """Create parent-child relationship in agent_subagents table."""
        db = await get_database()
        async with db.async_session_factory() as session:
            from sqlalchemy import text

            await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id) "
                    "VALUES (:parent_id, :child_id) "
                    "ON CONFLICT (parent_id, child_id) DO NOTHING"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            await session.commit()

    @staticmethod
    async def get_available_tools() -> list[dict[str, Any]]:
        """Get catalog of all available tools (code-based + tenant's user-created)."""
        from framework.registry import tool_registry

        all_tools = await tool_registry.list_all_tools_scoped()
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "icon": getattr(tool, "icon", None),
                "icon_color": getattr(tool, "icon_color", None),
                "group": getattr(tool, "group", None),
                "tags": getattr(tool, "tags", []),
                "role": getattr(tool, "role", "tool"),
                "requires_approval": bool(tool.requires_approval()) if hasattr(tool, "requires_approval") else False,
            }
            for tool in all_tools
        ]
