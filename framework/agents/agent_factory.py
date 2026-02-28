"""
Agent Factory - Creates agent instances from database records.

This is the ONLY way agents should be instantiated.
The factory maintains a mapping between agent names and Python implementation classes.
"""

import logging
from typing import Any

from framework.agents.agent import Agent
from framework.registry import global_tool_registry
from framework.database.connection import get_database

logger = logging.getLogger(__name__)


class AgentFactory:
    """
    Factory for creating agent instances from database records.

    This factory maintains a mapping between agent names and Python implementation classes.
    It ensures all agents are created with proper database-backed configuration.
    """

    # Mapping of agent name to implementation class
    _implementations: dict[str, type[Agent]] = {}

    @classmethod
    def ensure_implementations_registered(cls) -> None:
        """
        Ensure system agent implementations are registered in this process.

        Worker processes do not run API lifespan startup, so they must bootstrap
        agent implementations explicitly before create_from_db().
        """
        if cls._implementations:
            return
        try:
            from agents import register_agent_implementations
        except Exception as exc:
            raise RuntimeError(
                "Failed to import agent implementations bootstrap module 'agents'."
            ) from exc

        register_agent_implementations()
        if not cls._implementations:
            raise RuntimeError(
                "Agent implementation bootstrap completed but no implementations were registered."
            )

    @classmethod
    def register_implementation(cls, agent_name: str, implementation_class: type[Agent]) -> None:
        """
        Register an agent implementation class.

        Args:
            agent_name: The agent name (e.g., 'MainAgent', 'SalesforceAgent')
            implementation_class: The Python class implementing this agent

        Raises:
            ValueError: If agent name is already registered
        """
        if agent_name in cls._implementations:
            existing = cls._implementations[agent_name]
            if existing != implementation_class:
                raise ValueError(f"Agent '{agent_name}' already registered to {existing.__name__}")
            # Same class, just return
            return

        cls._implementations[agent_name] = implementation_class
        logger.info(f"Registered agent implementation: {agent_name} -> {implementation_class.__name__}")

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

        # Check implementation type: 'system' (code-defined) or 'user' (UI-created)
        implementation_type = getattr(agent_data, 'implementation_type', 'system')
        
        if implementation_type == 'user':
            # User-created agent: No Python class, use base SubAgent
            from framework.agents.sub_agent import SubAgent
            
            logger.info(f"Creating user-defined agent '{agent_data.name}' without Python class")
            
            agent = SubAgent(
                config=agent_data,
                llm_service=llm_service,
            )
            
            # Store database agent_id
            agent._db_agent_id = agent_id
            
            # Initialize to register capability tools
            agent._ensure_initialized()
            
            # Load tool assignments from metadata
            tool_assignments = agent_data.metadata.get('tool_assignments', []) if agent_data.metadata else []
            if tool_assignments:
                tenant_state = await global_tool_registry.get_tenant_state()
                for tool_name in tool_assignments:
                    tool = global_tool_registry.get_tool(tool_name)
                    if not tool:
                        tool = tenant_state.get_user_tool(tool_name)
                    if tool:
                        agent.register_tool(tool)
                        logger.debug(f"Loaded tool '{tool_name}' for user agent '{agent.name}'")
                    else:
                        logger.warning(f"Tool '{tool_name}' not found in registry for user agent '{agent.name}'")
            
            logger.info(f"Created user agent '{agent.name}' with {len(tool_assignments)} assigned tools")
            return agent
        
        # System agent: Has Python class
        # Look up implementation by agent name
        agent_name = agent_data.name

        # Ensure this process has system agent implementations loaded.
        cls.ensure_implementations_registered()

        # Get implementation class
        impl_class = cls._implementations.get(agent_name)
        if not impl_class:
            raise ValueError(
                "Invariant violation: missing implementation for system agent "
                f"'{agent_name}'. Available implementations: {list(cls._implementations.keys())}"
            )

        # Create instance with DB configuration
        agent = impl_class(
            config=agent_data,
            llm_service=llm_service,
        )

        # Store the database agent_id on the instance
        agent._db_agent_id = agent_id

        # Initialize the agent to register capability tools and decorator-based tools
        agent._ensure_initialized()

        # Re-scope tools using tenant-aware filtering.
        # _ensure_initialized used global-only decorator filtering; tenant-scoped
        # filtering ensures DB assignments (agent_tools table) are respected and
        # user-created tools from the tenant's DB are included.
        scoped_tools = await global_tool_registry.get_tools_for_agent_scoped(agent.name)
        scoped_tool_ids = {t.id for t in scoped_tools}

        # Remove tools that aren't in the scoped set for this tenant
        for name in list(agent.tool_manager._tools_by_name.keys()):
            tool = agent.tool_manager._tools_by_name[name]
            if tool.id not in scoped_tool_ids:
                agent.tool_manager.remove_tool(name)

        # Add scoped tools not yet registered (e.g., user-created tools)
        agent._register_tools(scoped_tools)

        # Load knowledge bases from database (agent_kbs junction table)
        await cls._load_agent_kbs(agent, agent_id)

        # Load sub-agents if this is the main agent
        if agent_name == "MainAgent":
            await cls._load_sub_agents(agent, agent_id)

        logger.info(f"Created agent '{agent.name}' (ID: {agent_id}) from database")
        return agent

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

            # Fetch tool names first, then close session before registering tools
            tool_names: list[str] = []
            
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

                async with db.async_session_factory() as session:
                    result = await session.execute(
                        text("SELECT tool_name FROM agent_tools WHERE agent_id = :agent_id"),
                        {"agent_id": agent_id},
                    )
                    tool_assignments = result.fetchall()
                    tool_names = [row[0] for row in tool_assignments]

            # Register tools outside the session context
            # Look up tools from both global registry (code tools) and tenant state (user tools)
            tenant_state = await global_tool_registry.get_tenant_state()
            for tool_name in tool_names:
                tool = global_tool_registry.get_tool(tool_name)
                if not tool:
                    tool = tenant_state.get_user_tool(tool_name)
                if tool:
                    agent.register_tool(tool)
                    logger.debug(f"Loaded tool '{tool_name}' for agent '{agent.name}'")
                else:
                    logger.warning(f"Tool '{tool_name}' not found in registry for agent '{agent.name}'")

        except Exception as e:
            # Table might not exist yet (before migration)
            logger.debug(f"Could not load tools for agent {agent_id}: {e}")

    @classmethod
    async def _load_agent_kbs(cls, agent: Agent, agent_id: str) -> None:
        """
        Load knowledge base associations from database and set them on the agent.

        Note: This requires the agent_kbs table from migration 034.
        If the table doesn't exist yet, this silently continues.

        Args:
            agent: Agent instance to set KBs on
            agent_id: Database ID of the agent
        """
        try:
            db = await get_database()
            if not db:
                return

            # Fetch KB IDs from junction table
            kb_ids: list[str] = []
            
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

                async with db.async_session_factory() as session:
                    result = await session.execute(
                        text("SELECT kb_id::text FROM agent_kbs WHERE agent_id = :agent_id AND is_active = true"),
                        {"agent_id": agent_id},
                    )
                    kb_assignments = result.fetchall()
                    kb_ids = [row[0] for row in kb_assignments]

            # Set KB IDs on the agent's internal list
            if kb_ids:
                agent._registered_knowledge_bases = kb_ids
                logger.debug(f"Loaded {len(kb_ids)} knowledge bases for agent '{agent.name}'")

        except Exception as e:
            # Table might not exist yet (before migration)
            logger.debug(f"Could not load KBs for agent {agent_id}: {e}")

    @classmethod
    async def _load_sub_agents(cls, master_agent: Agent, master_id: str) -> None:
        """
        Load sub-agent relationships from database and register them as tools.

        CRITICAL: Sub-agents must be registered as TOOLS with the master agent
        so the LLM can call them. Simply storing IDs is not enough!

        Note: This requires the agent_subagents table.
        If the table doesn't exist yet, this silently continues.

        Args:
            master_agent: Master agent instance
            master_id: Database ID of the master agent
        """
        try:
            db = await get_database()
            if not db:
                return

            # Fetch relationship IDs first, then close the session before loading sub-agents
            # This prevents connection pool exhaustion from nested create_from_db calls
            child_ids: list[str] = []
            
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

                async with db.async_session_factory() as session:
                    result = await session.execute(
                        text("SELECT child_id FROM agent_subagents WHERE parent_id = :parent_id"),
                        {"parent_id": master_id},
                    )
                    relationships = result.fetchall()
                    child_ids = [str(row[0]) for row in relationships]
            
            if not child_ids:
                return
                
            logger.info(f"Loading {len(child_ids)} sub-agents for master agent '{master_agent.name}'")

            # Now load each sub-agent outside the session context
            seen_child_ids: set[str] = set()
            for child_id in child_ids:
                try:
                    if child_id in seen_child_ids:
                        continue
                    seen_child_ids.add(child_id)

                    # Load the full sub-agent instance and register as tool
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
                            f"Registered sub-agent '{sub_agent.name}' as tool for '{master_agent.name}'"
                        )
                    else:
                        logger.warning("Master agent missing register_sub_agent method")

                except ValueError as e:
                    logger.error(f"Invariant violation loading sub-agent {child_id}: {e}")
                    raise
                except Exception as e:
                    logger.error(f"Failed to load and register sub-agent {child_id}: {e}")
                    raise

        except Exception as e:
            logger.error(f"Could not load sub-agents for agent {master_id}: {e}")
            raise

    @classmethod
    def list_implementations(cls) -> dict[str, type[Agent]]:
        """
        Get all registered implementations.

        Returns:
            Dictionary mapping agent names to implementation classes
        """
        return cls._implementations.copy()

    @classmethod
    def is_registered(cls, agent_name: str) -> bool:
        """
        Check if an agent has a registered implementation.

        Args:
            agent_name: Agent name to check

        Returns:
            True if registered, False otherwise
        """
        return agent_name in cls._implementations

    @classmethod
    def clear_registrations(cls) -> None:
        """
        Clear all registered implementations.

        Useful for testing.
        """
        cls._implementations.clear()
        logger.debug("Cleared all agent implementations")
