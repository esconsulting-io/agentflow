"""
Agent ID Cache - Single source of truth for agent IDs from database.

This module provides a centralized cache for agent IDs loaded from the database.
All agent registration should use IDs from this cache to ensure consistency
between the database and runtime state.
"""

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Global cache of agent_name -> agent_id mappings from database
_agent_id_cache: dict[str, str] = {}


async def load_agent_ids_from_database() -> dict[str, str]:
    """
    Load all agent IDs from the database into the cache.

    This should be called once during application startup before any agents
    are registered. It ensures all agent IDs come from the database.

    DATABASE IS REQUIRED - This function will raise an exception if the
    database is not configured or cannot be accessed.

    Returns:
        Dict mapping agent_name to agent_id

    Raises:
        RuntimeError: If database is not configured or cannot be accessed
    """
    global _agent_id_cache

    from framework.database.connection import is_database_configured
    from framework.services.agent_persistence_service import AgentPersistenceService

    # Database is a hard requirement
    if not is_database_configured():
        raise RuntimeError(
            "DATABASE_URL is required but not configured. "
            "Please set DATABASE_URL environment variable to a valid PostgreSQL connection string."
        )

    try:
        # Load all agents from database
        agents = await AgentPersistenceService.load_agents_from_database()

        # Build cache
        agent_id_map = {agent.name: agent.agent_id for agent in agents}

        _agent_id_cache = agent_id_map
        logger.info(f"✅ Loaded {len(_agent_id_cache)} agent IDs from database into cache")

        for name, agent_id in _agent_id_cache.items():
            logger.debug(f"  - {name}: {agent_id}")

        return _agent_id_cache

    except Exception as e:
        logger.error(f"❌ Failed to load agent IDs from database: {e}")
        raise RuntimeError(f"Failed to load agent IDs from database: {e}") from e


def get_agent_id(agent_name: str) -> str | None:
    """
    Get agent ID from cache for the given agent name.

    Args:
        agent_name: Name of the agent

    Returns:
        Agent ID if found in cache, None otherwise
    """
    agent_id = _agent_id_cache.get(agent_name)
    if agent_id:
        logger.debug(f"Retrieved agent ID from cache for {agent_name}: {agent_id}")
    else:
        logger.debug(f"No cached agent ID found for {agent_name}")
    return agent_id


def cache_agent_id(agent_name: str, agent_id: str) -> None:
    """
    Cache an agent ID (used when creating new agents).

    Args:
        agent_name: Name of the agent
        agent_id: Agent ID to cache
    """
    global _agent_id_cache
    _agent_id_cache[agent_name] = agent_id
    logger.debug(f"Cached agent ID for {agent_name}: {agent_id}")


def clear_cache() -> None:
    """Clear the agent ID cache (useful for testing)."""
    global _agent_id_cache
    _agent_id_cache.clear()
    logger.debug("Cleared agent ID cache")


def get_all_cached_ids() -> dict[str, str]:
    """
    Get all cached agent IDs.

    Returns:
        Dictionary mapping agent names to agent IDs
    """
    return _agent_id_cache.copy()
