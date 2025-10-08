"""
Agent Persistence Service

This service handles persisting and loading agents from the database,
including creation of default agents when none exist.
"""

import uuid
from datetime import datetime
from typing import Any

from config.settings import MASTER_AGENT_NAME
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig

logger = get_logger()


class AgentPersistenceService:
    """Service for managing agent persistence in the database."""

    @staticmethod
    async def create_default_agent() -> AgentConfig:
        """Create a default master agent configuration."""
        agent_id = str(uuid.uuid4())

        # Try to get persistent ID
        try:
            from config.agent_persistence import ensure_agent_id

            agent_id = ensure_agent_id(MASTER_AGENT_NAME)
            logger.info(f"Using persistent ID for default agent: {agent_id}")
        except (ImportError, Exception) as e:
            logger.warning(f"Persistence module error: {e}, using UUID: {agent_id}")

        default_agent = AgentConfig(
            agent_id=agent_id,
            name=MASTER_AGENT_NAME,
            description="Default master agent with comprehensive AI capabilities",
            icon="robot",
            tool_count=0,  # Will be updated after registration
            sub_agent_count=0,  # Will be updated after registration
            llm_config={
                "model": "openai/gpt-4o",
                "temperature": 0.7,
                "max_tokens": 4000,
            },
            system_prompt=(
                "You are an AI assistant designed to help users with a wide variety of tasks. "
                "You have access to many tools and capabilities that allow you to:\n\n"
                "- Search and retrieve information from knowledge bases\n"
                "- Execute code and perform calculations\n"
                "- Interact with external services and APIs\n"
                "- Plan complex multi-step tasks\n"
                "- Reason through problems step by step\n"
                "- Reflect on your responses to improve quality\n\n"
                "You should be helpful, accurate, and thorough in your responses. "
                "When using tools, explain what you're doing and why. "
                "If you're unsure about something, say so and suggest how you might find the answer."
            ),
            custom_instructions=(
                "Always strive to be helpful, accurate, and transparent " "about your capabilities and limitations."
            ),
            additional_context={
                "creation_reason": "default_agent",
                "auto_created": True,
            },
            examples=[
                {
                    "input": "What is the capital of France?",
                    "output": "The capital of France is Paris.",
                },
                {
                    "input": "Can you help me plan a project?",
                    "output": (
                        "I'd be happy to help you plan a project! I can break down complex tasks, "
                        "create timelines, and suggest implementation strategies. "
                        "What kind of project are you working on?"
                    ),
                },
            ],
            max_turns=20,
            enable_planning=True,
            enable_reasoning=True,
            enable_reflection=True,
            enable_retrieval=True,
            max_reflection_attempts=3,
            knowledge_bases=[],  # Will be populated based on available KBs
            max_conversation_messages=100,
            target_conversation_messages=50,
            preserve_recent_turns=20,
            metadata={
                "created_by": "system",
                "version": "1.0.0",
                "default_agent": True,
            },
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
        )

        logger.info(f"Created default agent configuration: {default_agent.name} (ID: {default_agent.agent_id})")
        return default_agent

    @staticmethod
    async def load_agents_from_database() -> list[AgentConfig]:
        """Load all active agents from the database."""
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot load agents")
                return []

            agents = await db.list_agents(active_only=True, limit=100)
            logger.info(f"Loaded {len(agents)} agents from database")
            return agents
        except Exception as e:
            logger.error(f"Failed to load agents from database: {e}")
            return []

    @staticmethod
    async def save_agent_to_database(agent_data: AgentConfig) -> bool:
        """Save an agent to the database."""
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot save agent")
                return False

            saved_agent = await db.create_agent(agent_data)
            if saved_agent:
                logger.info(f"Saved agent to database: {saved_agent.name} (ID: {saved_agent.agent_id})")
                return True
            else:
                logger.error(f"Failed to save agent to database: {agent_data.name}")
                return False
        except Exception as e:
            logger.error(f"Error saving agent to database: {e}")
            return False

    @staticmethod
    async def update_agent_in_database(agent_id: str, updates: dict[str, Any]) -> bool:
        """Update an agent in the database."""
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot update agent")
                return False

            updated_agent = await db.update_agent(agent_id, updates)
            if updated_agent:
                logger.info(f"Updated agent in database: {agent_id}")
                return True
            else:
                logger.error(f"Failed to update agent in database: {agent_id}")
                return False
        except Exception as e:
            logger.error(f"Error updating agent in database: {e}")
            return False

    @staticmethod
    async def get_agent_from_database(agent_id: str) -> AgentConfig | None:
        """Get a specific agent from the database."""
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot get agent")
                return None

            agent = await db.get_agent(agent_id)
            if agent:
                logger.debug(f"Retrieved agent from database: {agent.name} (ID: {agent_id})")
            return agent
        except Exception as e:
            logger.error(f"Error retrieving agent from database: {e}")
            return None

    @staticmethod
    async def get_agent_by_name(name: str) -> AgentConfig | None:
        """Get a specific agent from the database by name."""
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot get agent")
                return None

            agent = await db.get_agent_by_name(name)
            if agent:
                logger.debug(f"Retrieved agent from database: {agent.name}")
            return agent
        except Exception as e:
            logger.error(f"Error retrieving agent by name from database: {e}")
            return None

    @staticmethod
    async def ensure_default_agent_exists() -> AgentConfig:
        """
        Ensure a default agent exists in the database.

        If no agents exist, creates and saves a default agent.
        If agents exist, returns the master agent or first active agent.

        Returns:
            AgentConfig: The default agent to use
        """
        try:
            # Try to get master agent by name first
            master_agent = await AgentPersistenceService.get_agent_by_name(MASTER_AGENT_NAME)
            if master_agent:
                logger.info(f"Using existing master agent: {master_agent.name} (ID: {master_agent.agent_id})")
                return master_agent

            # Load existing agents
            existing_agents = await AgentPersistenceService.load_agents_from_database()

            if existing_agents:
                # Return the first active agent
                default_agent = existing_agents[0]
                logger.info(f"Using existing agent as default: {default_agent.name} (ID: {default_agent.agent_id})")
                return default_agent

            # No agents exist - create default
            logger.info("No agents found in database, creating default agent")
            default_agent = await AgentPersistenceService.create_default_agent()

            # Save to database if configured
            db = await get_database()
            if db is not None:
                success = await AgentPersistenceService.save_agent_to_database(default_agent)
                if not success:
                    logger.warning("Failed to save default agent to database, but will continue with in-memory agent")
            else:
                logger.debug("Database not configured, using in-memory default agent")

            return default_agent

        except Exception as e:
            logger.error(f"Error ensuring default agent exists: {e}")
            # Fallback to creating in-memory default agent
            return await AgentPersistenceService.create_default_agent()

    @staticmethod
    async def sync_agent_to_database(agent, agent_id: str) -> None:
        """
        Sync an agent instance to the database.

        This updates the database record with current agent statistics
        like tool count and sub-agent count.

        Args:
            agent: Agent instance to sync
            agent_id: Agent ID in the registry
        """
        try:
            db = await get_database()
            if db is None:
                logger.debug("Database not configured, cannot sync agent")
                return

            # Gather current agent statistics
            tool_count = len(agent.tool_manager.list_tools()) if hasattr(agent, "tool_manager") else 0
            sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0

            # Get available knowledge bases
            knowledge_bases = []
            try:
                from framework.knowledge.knowledge_base import KnowledgeBase

                all_kbs = KnowledgeBase.list()
                knowledge_bases = [kb.name for kb in all_kbs]
            except Exception as kb_error:
                logger.debug(f"Could not retrieve knowledge bases: {kb_error}")

            # Prepare updates
            updates = {
                "tool_count": tool_count,
                "sub_agent_count": sub_agent_count,
                "knowledge_bases": knowledge_bases,
                "updated_at": datetime.utcnow(),
            }

            # Update in database
            success = await AgentPersistenceService.update_agent_in_database(agent_id, updates)
            if success:
                logger.debug(
                    f"Synced agent '{agent.name}' to database: {tool_count} tools, {sub_agent_count} sub-agents"
                )
            else:
                logger.warning(f"Failed to sync agent '{agent.name}' to database")

        except Exception as e:
            logger.error(f"Error syncing agent to database: {e}")

    @staticmethod
    async def convert_agent_data_to_agent_instance(agent_data: AgentConfig):
        """
        Convert AgentConfig from database to an Agent instance.

        Args:
            agent_data: AgentConfig from database

        Returns:
            Agent instance configured according to the data

        Note: This is a complex operation that requires the Agent class to be
        fully initialized with all tools and sub-agents. For now, we recommend
        loading agent configurations and applying them to existing agent instances.
        """
        try:
            from framework.agents.agent import Agent

            # Create agent instance
            # Note: This is simplified - full implementation would need to handle
            # tool registration, sub-agent initialization, etc.
            agent = Agent(
                name=agent_data.name,
                description=agent_data.description,
                llm_config=agent_data.llm_config,
            )

            logger.info(f"Converted agent data to instance: {agent.name}")
            return agent

        except Exception as e:
            logger.error(f"Error converting agent data to instance: {e}")
            raise


# Export main class
__all__ = ["AgentPersistenceService"]
