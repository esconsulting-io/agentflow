"""
Agent Factory - Creates agent instances from database records.

This is the ONLY way agents should be instantiated in the new architecture.
The factory maintains a mapping between database agent_type values and
Python implementation classes.
"""

import logging
from typing import Any

from framework.agents.agent import Agent
from framework.database.connection import get_database
from framework.models.agent_models import AgentConfig

logger = logging.getLogger(__name__)


class AgentFactory:
    """
    Factory for creating agent instances from database records.

    This factory maintains a mapping between database agent_type values
    (or name for backward compatibility) and Python implementation classes.
    It ensures all agents are created with proper database-backed configuration.
    """

    # Mapping of agent_type (from DB) to implementation class
    # This replaces the decorator-based registration
    _implementations: dict[str, type[Agent]] = {}

    # Cache name-to-type mappings for backward compatibility
    _name_to_type: dict[str, str] = {
        "MainAgent": "master",
        "MasterAgent": "master",
        "SalesforceAgent": "salesforce",
        "MeetingsAgent": "meetings",
        "WordOfTheDayAgent": "secret",
        "SecretAgent": "secret",
    }

    @classmethod
    def register_implementation(cls, agent_type: str, implementation_class: type[Agent]) -> None:
        """
        Register an agent implementation class.

        Args:
            agent_type: The agent type string (e.g., 'master', 'salesforce')
            implementation_class: The Python class implementing this agent type

        Raises:
            ValueError: If agent type is already registered
        """
        if agent_type in cls._implementations:
            existing = cls._implementations[agent_type]
            if existing != implementation_class:
                raise ValueError(f"Agent type '{agent_type}' already registered to {existing.__name__}")
            # Same class, just return
            return

        cls._implementations[agent_type] = implementation_class
        logger.info(f"Registered agent implementation: {agent_type} -> {implementation_class.__name__}")

    @classmethod
    async def create_from_db(cls, agent_id: str, llm_service: Any = None) -> Agent:
        """
        Create an agent instance from a database record.

        This is the PRIMARY method for creating agents. It:
        1. Fetches the agent configuration from database
        2. Looks up the implementation class
        3. Instantiates the agent with DB configuration
        4. Sets up all relationships (tools, sub-agents)

        Args:
            agent_id: UUID of the agent in database
            llm_service: Optional LLM service to inject

        Returns:
            Configured agent instance

        Raises:
            ValueError: If agent not found or no implementation available
        """
        db = await get_database()
        if not db:
            raise ValueError("Database not configured. Cannot create agent from database.")

        # Fetch agent record
        agent_data = await db.get_agent(agent_id)
        if not agent_data:
            raise ValueError(f"Agent {agent_id} not found in database")

        # Check implementation type (new in migration 011)
        implementation_type = getattr(agent_data, 'implementation_type', 'code')
        
        if implementation_type == 'dynamic':
            # Dynamic agent: No Python class, use base SubAgent
            from framework.agents.sub_agent import SubAgent
            
            logger.info(f"Creating dynamic agent '{agent_data.name}' without Python class")
            
            agent = SubAgent(
                name=agent_data.name,
                description=agent_data.description,
                icon=agent_data.icon,
                icon_type=getattr(agent_data, 'icon_type', 'heroicon'),
                llm_service=llm_service,
                llm_config=agent_data.llm_config,
                system_prompt=agent_data.system_prompt,
                custom_instructions=agent_data.custom_instructions,
                enable_retrieval=agent_data.enable_retrieval,
                enable_planning=agent_data.enable_planning,
                enable_reasoning=agent_data.enable_reasoning,
                enable_reflection=agent_data.enable_reflection,
                max_reflection_attempts=agent_data.max_reflection_attempts,
                max_turns=agent_data.max_turns,
                max_conversation_messages=agent_data.max_conversation_messages,
                target_conversation_messages=agent_data.target_conversation_messages,
                preserve_recent_turns=agent_data.preserve_recent_turns,
            )
            
            # Store database agent_id
            agent._db_agent_id = agent_id
            
            # Initialize to register capability tools
            agent._ensure_initialized()
            
            # Load tool assignments from metadata
            tool_assignments = agent_data.metadata.get('tool_assignments', []) if agent_data.metadata else []
            if tool_assignments:
                from framework.registry import global_tool_registry
                for tool_name in tool_assignments:
                    tool = global_tool_registry.get_tool(tool_name)
                    if tool:
                        agent.register_tool(tool)
                        logger.debug(f"Loaded tool '{tool_name}' for dynamic agent '{agent.name}'")
                    else:
                        logger.warning(f"Tool '{tool_name}' not found in registry for dynamic agent '{agent.name}'")
            
            logger.info(f"Created dynamic agent '{agent.name}' with {len(tool_assignments)} assigned tools")
            return agent
        
        # Code-based agent: Has Python class
        # Determine agent type (from metadata or name mapping)
        agent_type = cls._get_agent_type(agent_data)

        # Get implementation class
        impl_class = cls._implementations.get(agent_type)
        if not impl_class:
            # Fallback to base Agent class for unknown types
            logger.warning(
                f"No implementation registered for agent type '{agent_type}'. "
                f"Using base Agent class. Available types: {list(cls._implementations.keys())}"
            )
            impl_class = Agent

        # Create instance with DB configuration
        agent = impl_class(
            name=agent_data.name,
            description=agent_data.description,
            icon=agent_data.icon,
            icon_type=getattr(agent_data, 'icon_type', 'heroicon'),
            llm_service=llm_service,
            llm_config=agent_data.llm_config,
            system_prompt=agent_data.system_prompt,
            enable_retrieval=agent_data.enable_retrieval,
            enable_planning=agent_data.enable_planning,
            enable_reasoning=agent_data.enable_reasoning,
            enable_reflection=agent_data.enable_reflection,
            max_reflection_attempts=agent_data.max_reflection_attempts,
            max_turns=agent_data.max_turns,
            max_conversation_messages=agent_data.max_conversation_messages,
            target_conversation_messages=agent_data.target_conversation_messages,
            preserve_recent_turns=agent_data.preserve_recent_turns,
        )

        # Store the database agent_id on the instance
        agent._db_agent_id = agent_id

        # Initialize the agent to register its tools from decorators
        # This will call _register_capability_tools and _register_agent_specific_tools
        agent._ensure_initialized()

        # Note: No need to reload_tools_from_registry() here since tools are loaded
        # before agents during startup. _ensure_initialized() already registered all tools.

        # Load additional tools from database (if agent_tools table exists)
        # This is for future use when we have an agent_tools table
        await cls._load_agent_tools(agent, agent_id)

        # Load sub-agents if this is a master agent
        if agent_type == "master":
            await cls._load_sub_agents(agent, agent_id)

        logger.info(f"Created agent '{agent.name}' (ID: {agent_id}, type: {agent_type}) from database")
        return agent

    @classmethod
    def _get_agent_type(cls, agent_data: AgentConfig) -> str:
        """
        Determine agent type from agent data.

        Checks multiple sources in order:
        1. agent_type field (from database column)
        2. metadata.agent_type (backward compatibility)
        3. Name-based mapping (backward compatibility)
        4. Default to 'generic'

        Args:
            agent_data: Agent configuration from database

        Returns:
            Agent type string
        """
        # Check agent_type field first (most direct)
        if hasattr(agent_data, "agent_type") and agent_data.agent_type:
            return agent_data.agent_type

        # Check metadata for agent_type (backward compatibility)
        if agent_data.metadata and "agent_type" in agent_data.metadata:
            return agent_data.metadata["agent_type"]

        # Check name-based mapping for backward compatibility
        if agent_data.name in cls._name_to_type:
            return cls._name_to_type[agent_data.name]

        # Default to generic
        return "generic"

    @classmethod
    async def _load_agent_tools(cls, agent: Agent, agent_id: str) -> None:
        """
        Load and attach tools to agent from database.

        Note: This requires the agent_tools table from migration 004.
        If the table doesn't exist yet, this silently continues.

        Args:
            agent: Agent instance to attach tools to
            agent_id: Database ID of the agent
        """
        try:
            db = await get_database()
            if not db:
                return

            # Try to query agent_tools table
            # This uses the PostgreSQL session directly for custom query
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

                async with db.async_session_factory() as session:
                    result = await session.execute(
                        text("SELECT tool_name, config FROM agent_tools WHERE agent_id = :agent_id"),
                        {"agent_id": agent_id},
                    )
                    tool_assignments = result.fetchall()

                    for row in tool_assignments:
                        tool_name = row[0]
                        config = row[1] or {}

                        # Get tool from global registry
                        # Tools are registered globally, so we can look them up
                        from framework.registry import global_tool_registry

                        tool = global_tool_registry.get_tool(tool_name)
                        if tool:
                            agent.register_tool(tool, config)
                            logger.debug(f"Loaded tool '{tool_name}' for agent '{agent.name}'")
                        else:
                            logger.warning(f"Tool '{tool_name}' not found in registry for agent '{agent.name}'")

        except Exception as e:
            # Table might not exist yet (before migration)
            logger.debug(f"Could not load tools for agent {agent_id}: {e}")

    @classmethod
    async def _load_sub_agents(cls, master_agent: Agent, master_id: str) -> None:
        """
        Load sub-agent relationships from database and register them as tools.

        CRITICAL: Sub-agents must be registered as TOOLS with the master agent
        so the LLM can call them. Simply storing IDs is not enough!

        Note: This requires the agent_relationships table from migration 003.
        If the table doesn't exist yet, this silently continues.

        Args:
            master_agent: Master agent instance
            master_id: Database ID of the master agent
        """
        try:
            db = await get_database()
            if not db:
                return

            # Try to query agent_relationships table
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

                async with db.async_session_factory() as session:
                    result = await session.execute(
                        text("SELECT child_id FROM agent_relationships WHERE parent_id = :parent_id"),
                        {"parent_id": master_id},
                    )
                    relationships = result.fetchall()

                    logger.info(f"Loading {len(relationships)} sub-agents for master agent '{master_agent.name}'")

                    for row in relationships:
                        child_id = str(row[0])

                        try:
                            # CRITICAL: Load the full sub-agent instance and register as tool
                            # This ensures the master agent can call it via tool calling
                            sub_agent = await cls.create_from_db(child_id, llm_service=master_agent._llm_service)

                            # Register the sub-agent both as an agent AND as a tool
                            # register_sub_agent_id() for lazy loading reference
                            if hasattr(master_agent, "register_sub_agent_id"):
                                master_agent.register_sub_agent_id(child_id)

                            # register_sub_agent() to create tool wrapper and make it callable
                            if hasattr(master_agent, "register_sub_agent"):
                                master_agent.register_sub_agent(sub_agent)
                                logger.info(
                                    f"✅ Registered sub-agent '{sub_agent.name}' as tool for '{master_agent.name}'"
                                )
                            else:
                                logger.warning("Master agent missing register_sub_agent method")

                        except Exception as e:
                            logger.error(f"Failed to load and register sub-agent {child_id}: {e}")
                            continue

        except Exception as e:
            # Table might not exist yet (before migration)
            logger.debug(f"Could not load sub-agents for agent {master_id}: {e}")

    @classmethod
    def list_implementations(cls) -> dict[str, type[Agent]]:
        """
        Get all registered implementations.

        Returns:
            Dictionary mapping agent types to implementation classes
        """
        return cls._implementations.copy()

    @classmethod
    def is_registered(cls, agent_type: str) -> bool:
        """
        Check if an agent type has a registered implementation.

        Args:
            agent_type: Agent type to check

        Returns:
            True if registered, False otherwise
        """
        return agent_type in cls._implementations

    @classmethod
    def clear_registrations(cls) -> None:
        """
        Clear all registered implementations.

        Useful for testing.
        """
        cls._implementations.clear()
        logger.debug("Cleared all agent implementations")
