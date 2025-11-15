"""
Sub-Agent Service

Business logic for managing dynamic user-created sub-agents.
Handles creation, updates, deletion with tenant scoping and access control.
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
    async def create_sub_agent(
        parent_agent_id: str,
        tenant_id: str,
        user_id: str,
        name: str,
        description: str,
        system_prompt: str | None = None,
        llm_config: dict[str, Any] | None = None,
        icon: str | None = None,
        enable_planning: bool = False,
        enable_retrieval: bool = False,
        enable_reflection: bool = False,
        enable_reasoning: bool = False,
        custom_instructions: str | None = None,
        tool_assignments: list[str] | None = None,
        knowledge_bases: list[str] | None = None,
    ) -> AgentConfig:
        """
        Create a new user sub-agent (dynamic, tenant-scoped).
        
        Args:
            parent_agent_id: Parent agent UUID (usually MainAgent)
            tenant_id: Tenant UUID
            user_id: Creating user UUID
            name: Sub-agent name
            description: Sub-agent description
            system_prompt: Custom system prompt
            llm_config: LLM configuration
            icon: UI icon
            enable_planning: Enable planning capability
            enable_retrieval: Enable retrieval capability
            enable_reflection: Enable reflection capability
            enable_reasoning: Enable reasoning capability
            custom_instructions: Custom instructions
            tool_assignments: List of tool names to assign
            knowledge_bases: List of KB names for retrieval
            
        Returns:
            Created AgentConfig
        """
        db = await get_database()
        
        # Generate new agent ID
        agent_id = str(uuid.uuid4())
        
        # Build metadata with tool assignments and UI flags
        metadata = {
            'tool_assignments': tool_assignments or [],
            'ui_created': True,
            'created_via': 'api',
            'parent_agent_id': parent_agent_id,
        }
        
        # Create agent config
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
        
        # Save to database
        created = await db.create_agent(agent_config)
        
        # Create relationship with parent agent
        await SubAgentService._create_agent_relationship(parent_agent_id, agent_id)
        
        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id}) for tenant {tenant_id}")
        return created

    @staticmethod
    async def update_sub_agent(
        agent_id: str,
        tenant_id: str,
        updates: dict[str, Any],
    ) -> AgentConfig | None:
        """
        Update a sub-agent (tenant ownership required).
        
        Args:
            agent_id: Agent UUID
            tenant_id: Tenant UUID (for ownership verification)
            updates: Dictionary of fields to update
            
        Returns:
            Updated AgentConfig or None if not found/not authorized
        """
        db = await get_database()
        
        # Get agent and verify ownership
        agent = await db.get_agent(agent_id)
        if not agent:
            return None
        
        # Can't edit system agents
        if getattr(agent, 'is_system_agent', False):
            raise PermissionError("Cannot edit system agents")
        
        # Verify tenant ownership
        if getattr(agent, 'tenant_id', None) != tenant_id:
            raise PermissionError("Cannot edit agents from other tenants")
        
        # Update tool_assignments in metadata if provided
        if 'tool_assignments' in updates:
            current_metadata = agent.metadata or {}
            current_metadata['tool_assignments'] = updates.pop('tool_assignments')
            updates['metadata'] = current_metadata
            updates['tool_count'] = len(current_metadata['tool_assignments'])
        
        # Apply updates
        updates['updated_at'] = datetime.utcnow()
        updated = await db.update_agent(agent_id, updates)
        
        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_sub_agent(
        agent_id: str,
        tenant_id: str,
    ) -> bool:
        """
        Delete a sub-agent (tenant ownership required).
        
        Args:
            agent_id: Agent UUID
            tenant_id: Tenant UUID (for ownership verification)
            
        Returns:
            True if deleted, False if not found
            
        Raises:
            PermissionError: If trying to delete system agent or other tenant's agent
        """
        db = await get_database()
        
        # Get agent and verify ownership
        agent = await db.get_agent(agent_id)
        if not agent:
            return False
        
        # Can't delete system agents
        if getattr(agent, 'is_system_agent', False):
            raise PermissionError("Cannot delete system agents")
        
        # Can't delete main agent
        if agent.name == "MainAgent":
            raise PermissionError("Cannot delete main agent")
        
        # Verify tenant ownership
        if getattr(agent, 'tenant_id', None) != tenant_id:
            raise PermissionError("Cannot delete agents from other tenants")
        
        # Delete agent (CASCADE will handle relationships)
        success = await db.delete_agent(agent_id)
        
        if success:
            logger.info(f"Deleted sub-agent '{agent.name}' (ID: {agent_id})")
        
        return success

    @staticmethod
    async def list_sub_agents(
        parent_agent_id: str,
        tenant_id: str,
        include_system_agents: bool = True,
    ) -> list[AgentConfig]:
        """
        List sub-agents for a parent agent (tenant-aware).
        
        Args:
            parent_agent_id: Parent agent UUID
            tenant_id: Tenant UUID
            include_system_agents: Include system sub-agents (default True)
            
        Returns:
            List of sub-agent configs (system + tenant's custom)
        """
        db = await get_database()
        
        # Get all child relationships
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
        
        # Get agent configs and filter by tenant
        sub_agents = []
        for child_id in child_ids:
            agent = await db.get_agent(child_id)
            if agent:
                is_system = getattr(agent, 'is_system_agent', False)
                agent_tenant_id = getattr(agent, 'tenant_id', None)
                
                # Include if: system agent OR belongs to tenant
                if (include_system_agents and is_system) or (agent_tenant_id == tenant_id):
                    sub_agents.append(agent)
        
        return sub_agents

    @staticmethod
    async def _create_agent_relationship(parent_id: str, child_id: str) -> None:
        """Create parent-child relationship in agent_relationships table."""
        db = await get_database()
        
        try:
            async with db.async_session_factory() as session:
                from sqlalchemy import text
                await session.execute(
                    text("""
                        INSERT INTO agent_relationships (parent_id, child_id)
                        VALUES (:parent_id, :child_id)
                        ON CONFLICT (parent_id, child_id) DO NOTHING
                    """),
                    {"parent_id": parent_id, "child_id": child_id}
                )
                await session.commit()
        except Exception as e:
            logger.error(f"Failed to create agent relationship: {e}")
            raise

    @staticmethod
    async def get_available_tools() -> list[dict[str, Any]]:
        """
        Get catalog of all available tools from global registry.
        
        Returns:
            List of tool information dictionaries
        """
        from framework.registry import global_tool_registry
        
        all_tools = global_tool_registry.list_all_tools()
        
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
            for tool in all_tools
        ]

