"""
Sub-agent service for managing dynamic user-created sub-agents with tenant scoping.
"""
import uuid
from datetime import datetime
from typing import Any

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig

logger = get_logger()


class SubAgentService:
    """Service for managing sub-agents with tenant isolation."""

    @staticmethod
    async def create_sub_agent(parent_agent_id: str, tenant_id: str, user_id: str, name: str, description: str,
                               system_prompt: str | None = None, llm_config: dict[str, Any] | None = None,
                               icon: str | None = None, enable_planning: bool = False, enable_retrieval: bool = False,
                               enable_reflection: bool = False, enable_reasoning: bool = False,
                               custom_instructions: str | None = None, tool_assignments: list[str] | None = None,
                               knowledge_bases: list[str] | None = None) -> AgentConfig:
        """Create a new user sub-agent (dynamic, tenant-scoped)."""
        db = await get_database()
        agent_id = str(uuid.uuid4())
        metadata = {
            'tool_assignments': tool_assignments or [],
            'ui_created': True,
            'created_via': 'api',
            'parent_agent_id': parent_agent_id,
        }
        agent_config = AgentConfig(
            agent_id=agent_id,
            name=name,
            description=description,
            icon=icon or 'users',
            agent_type='generic',  # Dynamic agents use generic type
            tenant_id=tenant_id,
            created_by_user_id=user_id,
            is_system_agent=False,
            implementation_type='dynamic',
            tool_count=len(tool_assignments) if tool_assignments else 0,
            sub_agent_count=0,
            llm_config=llm_config or {},
            system_prompt=system_prompt,
            custom_instructions=custom_instructions,
            additional_context=None,
            examples=None,
            max_turns=10,
            enable_planning=enable_planning,
            enable_reasoning=enable_reasoning,
            enable_reflection=enable_reflection,
            enable_retrieval=enable_retrieval,
            max_reflection_attempts=3,
            planning_config=None,
            reasoning_config=None,
            reflection_config=None,
            retrieval_config=None,
            knowledge_bases=knowledge_bases or [],
            max_conversation_messages=50,
            target_conversation_messages=30,
            preserve_recent_turns=10,
            metadata=metadata,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
        )
        created = await db.create_agent(agent_config)
        await SubAgentService._create_agent_relationship(parent_agent_id, agent_id)
        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id}) for tenant {tenant_id}")
        return created

    @staticmethod
    async def update_sub_agent(agent_id: str, tenant_id: str, updates: dict[str, Any]) -> AgentConfig | None:
        """Update a sub-agent (tenant ownership required)."""
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if not agent:
            return None
        if getattr(agent, 'is_system_agent', False):
            raise PermissionError("Cannot edit system agents")
        if getattr(agent, 'tenant_id', None) != tenant_id:
            raise PermissionError("Cannot edit agents from other tenants")
        
        if 'tool_assignments' in updates:
            current_metadata = agent.metadata or {}
            current_metadata['tool_assignments'] = updates.pop('tool_assignments')
            updates['metadata'] = current_metadata
            updates['tool_count'] = len(current_metadata['tool_assignments'])
        
        updates['updated_at'] = datetime.utcnow()
        updated = await db.update_agent(agent_id, updates)
        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_sub_agent(agent_id: str, tenant_id: str) -> bool:
        """Delete a sub-agent (tenant ownership required)."""
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if not agent:
            return False
        if getattr(agent, 'is_system_agent', False):
            raise PermissionError("Cannot delete system agents")
        if agent.name == "MainAgent":
            raise PermissionError("Cannot delete main agent")
        if getattr(agent, 'tenant_id', None) != tenant_id:
            raise PermissionError("Cannot delete agents from other tenants")
        
        success = await db.delete_agent(agent_id)
        if success:
            logger.info(f"Deleted sub-agent '{agent.name}' (ID: {agent_id})")
        return success

    @staticmethod
    async def list_sub_agents(parent_agent_id: str, tenant_id: str, include_system_agents: bool = True) -> list[AgentConfig]:
        """List sub-agents for a parent agent (tenant-aware)."""
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                from sqlalchemy import text
                result = await session.execute(
                    text("SELECT child_id FROM agent_relationships WHERE parent_id = :parent_id"),
                    {"parent_id": parent_agent_id}
                )
                child_ids = [str(row[0]) for row in result.fetchall()]
        except Exception as e:
            logger.warning(f"Could not load agent relationships: {e}")
            child_ids = []
        
        sub_agents = []
        for child_id in child_ids:
            agent = await db.get_agent(child_id)
            if agent:
                is_system = getattr(agent, 'is_system_agent', False)
                if (include_system_agents and is_system) or (getattr(agent, 'tenant_id', None) == tenant_id):
                    sub_agents.append(agent)
        return sub_agents

    @staticmethod
    async def _create_agent_relationship(parent_id: str, child_id: str) -> None:
        """Create parent-child relationship in agent_relationships table. API verified: postgresql v14+"""
        db = await get_database()
        async with db.async_session_factory() as session:
            from sqlalchemy import text
            await session.execute(
                text("INSERT INTO agent_relationships (parent_id, child_id) VALUES (:parent_id, :child_id) ON CONFLICT (parent_id, child_id) DO NOTHING"),
                {"parent_id": parent_id, "child_id": child_id}
            )
            await session.commit()

    @staticmethod
    async def get_available_tools() -> list[dict[str, Any]]:
        """Get catalog of all available tools from global registry."""
        from framework.registry import global_tool_registry
        return [
            {
                'name': tool.name,
                'description': tool.description,
                'icon': getattr(tool, 'icon', None),
                'icon_color': getattr(tool, 'icon_color', None),
                'group': getattr(tool, 'group', None),
                'tags': getattr(tool, 'tags', []),
                'role': getattr(tool, 'role', 'tool'),
                'requires_approval': getattr(tool, 'require_approval', False),
            }
            for tool in global_tool_registry.list_all_tools()
        ]

