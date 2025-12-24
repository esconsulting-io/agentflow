"""
Database-Backed Agent Registry - Single source of truth for agents.

Replaces the in-memory AgentRegistry with database queries.
All agent lookups go to the database, with optional caching for performance.
"""

import asyncio
import logging
import time
from typing import Any

from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_database
from framework.models.agent_models import AgentConfig

logger = logging.getLogger(__name__)


class DatabaseBackedRegistry:
    """
    Registry that loads agents from database on-demand.

    Key differences from old registry:
    1. No in-memory storage of agents (except cache)
    2. All lookups go to database
    3. Lazy loading with TTL-based cache
    4. No registration method (agents are created via migrations/API)

    The cache is optional and can be disabled by setting cache_ttl to 0.
    """

    def __init__(self, cache_ttl: int = 300, llm_service: Any = None):
        """
        Initialize registry.

        Args:
            cache_ttl: Cache time-to-live in seconds (default 5 minutes)
                      Set to 0 to disable caching
            llm_service: Optional LLM service to inject into created agents
        """
        self._cache: dict[str, tuple[Agent, float]] = {}
        self._cache_ttl = cache_ttl
        self._name_to_id_cache: dict[str, str] = {}
        self._db = None
        self._llm_service = llm_service
        self._initialized = False

    async def initialize(self) -> None:
        """
        Initialize registry by connecting to database.

        Must be called during application startup before using the registry.

        Raises:
            RuntimeError: If database is not configured
        """
        self._db = await get_database()

        if not self._db:
            raise RuntimeError("Database not configured. DatabaseBackedRegistry requires DATABASE_URL to be set.")

        # Pre-populate name->id mappings for performance
        try:
            agents = await self._db.list_agents()
            for agent in agents:
                self._name_to_id_cache[agent.name] = agent.agent_id

            self._initialized = True
            logger.info(f"Registry initialized with {len(self._name_to_id_cache)} agents from database")
        except Exception as e:
            logger.error(f"Failed to initialize registry: {e}")
            raise

    def is_initialized(self) -> bool:
        """Check if registry has been initialized."""
        return self._initialized

    async def get_agent_by_id(self, agent_id: str, use_cache: bool = True) -> Agent | None:
        """
        Get agent by ID, loading from database if needed.

        Args:
            agent_id: UUID of the agent
            use_cache: Whether to use cache (default True)

        Returns:
            Agent instance or None if not found

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        # Check cache if enabled and requested
        if use_cache and self._cache_ttl > 0 and agent_id in self._cache:
            agent, timestamp = self._cache[agent_id]
            if time.time() - timestamp < self._cache_ttl:
                logger.debug(f"Returning cached agent {agent_id}")
                return agent
            else:
                # Cache expired
                del self._cache[agent_id]
                logger.debug(f"Cache expired for agent {agent_id}")

        # Load from database
        try:
            agent = await AgentFactory.create_from_db(agent_id, llm_service=self._llm_service)

            # Cache it if caching is enabled
            if self._cache_ttl > 0:
                self._cache[agent_id] = (agent, time.time())
                logger.debug(f"Cached agent {agent_id}")

            return agent

        except ValueError as e:
            logger.warning(f"Agent {agent_id} not found: {e}")
            return None
        except Exception as e:
            logger.error(f"Error loading agent {agent_id}: {e}")
            return None

    async def get_agent_by_name(self, name: str, use_cache: bool = True) -> Agent | None:
        """
        Get agent by name.

        Args:
            name: Agent name
            use_cache: Whether to use cache (default True)

        Returns:
            Agent instance or None if not found

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        # Look up agent_id from name cache
        agent_id = self._name_to_id_cache.get(name)

        if not agent_id:
            # Try database in case name cache is stale
            try:
                agent_data = await self._db.get_agent_by_name(name)
                if agent_data:
                    agent_id = agent_data.agent_id
                    self._name_to_id_cache[name] = agent_id
                else:
                    logger.debug(f"Agent with name '{name}' not found in database")
                    return None
            except Exception as e:
                logger.error(f"Error looking up agent by name '{name}': {e}")
                return None

        # Now get by ID
        return await self.get_agent_by_id(agent_id, use_cache=use_cache)

    async def list_all_agents(self) -> list[AgentConfig]:
        """
        List all agents from database.

        Returns:
            List of agent configurations from database

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            return await self._db.list_agents()
        except Exception as e:
            logger.error(f"Error listing agents: {e}")
            return []

    async def list_active_agents(self, tenant_id: str | None = None, include_system_agents: bool = True) -> list[AgentConfig]:
        """
        List only active agents from database (tenant-aware).

        Args:
            tenant_id: Optional tenant ID for filtering (returns system + tenant agents)
            include_system_agents: Whether to include system agents in results (default True)

        Returns:
            List of active agent configurations accessible to tenant

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            all_agents = await self._db.list_agents(active_only=True)
            
            if not tenant_id:
                # No tenant filtering - return all (admin view)
                return all_agents
            
            # Filter for tenant access
            accessible_agents = []
            for agent in all_agents:
                is_system = getattr(agent, 'is_system_agent', False)
                agent_tenant_id = getattr(agent, 'tenant_id', None)
                
                # Include if: system agent OR belongs to tenant
                if (include_system_agents and is_system) or (agent_tenant_id == tenant_id):
                    accessible_agents.append(agent)
            
            return accessible_agents
        except Exception as e:
            logger.error(f"Error listing active agents: {e}")
            return []

    async def agent_exists(self, agent_id: str) -> bool:
        """
        Check if an agent exists in the database.

        Args:
            agent_id: UUID of the agent to check

        Returns:
            True if agent exists, False otherwise

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            agent_data = await self._db.get_agent(agent_id)
            return agent_data is not None
        except Exception as e:
            logger.error(f"Error checking agent existence {agent_id}: {e}")
            return False

    async def invalidate_cache(self, agent_id: str | None = None) -> None:
        """
        Invalidate cache for specific agent or all agents.

        Args:
            agent_id: Specific agent to invalidate, or None for all
        """
        if agent_id:
            self._cache.pop(agent_id, None)
            logger.debug(f"Invalidated cache for agent {agent_id}")
        else:
            self._cache.clear()
            logger.info("Invalidated entire agent cache")

    async def refresh_name_cache(self) -> None:
        """
        Refresh the name->id mapping cache from database.

        This should be called after agents are created, updated, or deleted.

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            agents = await self._db.list_agents()
            self._name_to_id_cache.clear()
            for agent in agents:
                self._name_to_id_cache[agent.name] = agent.agent_id
            logger.info(f"Refreshed name cache with {len(self._name_to_id_cache)} agents")
        except Exception as e:
            logger.error(f"Error refreshing name cache: {e}")

    async def get_agent_count(self) -> int:
        """
        Get total count of agents in database.

        Returns:
            Number of agents

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            stats = await self._db.get_agent_stats()
            return stats.get("total_agents", 0)
        except Exception as e:
            logger.error(f"Error getting agent count: {e}")
            return 0

    async def search_agents(self, query: str, limit: int = 20) -> list[AgentConfig]:
        """
        Search agents by name or description.

        Args:
            query: Search query string
            limit: Maximum number of results

        Returns:
            List of matching agent configurations

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        try:
            return await self._db.search_agents(query, limit=limit)
        except Exception as e:
            logger.error(f"Error searching agents: {e}")
            return []

    def get_cache_stats(self) -> dict[str, Any]:
        """
        Get statistics about the cache.

        Returns:
            Dictionary with cache statistics
        """
        total_cached = len(self._cache)
        expired_count = 0
        current_time = time.time()

        for agent_id, (agent, timestamp) in self._cache.items():
            if current_time - timestamp >= self._cache_ttl:
                expired_count += 1

        return {
            "total_cached": total_cached,
            "active_cached": total_cached - expired_count,
            "expired_cached": expired_count,
            "cache_ttl": self._cache_ttl,
            "cache_enabled": self._cache_ttl > 0,
            "name_cache_size": len(self._name_to_id_cache),
        }

    async def clear_expired_cache(self) -> int:
        """
        Clear expired entries from cache.

        Returns:
            Number of expired entries removed
        """
        if self._cache_ttl == 0:
            return 0

        current_time = time.time()
        expired = []

        for agent_id, (agent, timestamp) in self._cache.items():
            if current_time - timestamp >= self._cache_ttl:
                expired.append(agent_id)

        for agent_id in expired:
            del self._cache[agent_id]

        if expired:
            logger.debug(f"Cleared {len(expired)} expired cache entries")

        return len(expired)

    def set_llm_service(self, llm_service: Any) -> None:
        """
        Set or update the LLM service for agent creation.

        Args:
            llm_service: LLM service to inject into created agents
        """
        self._llm_service = llm_service
        logger.debug("Updated LLM service for registry")

    # ============================================================================
    # LEGACY COMPATIBILITY METHODS
    # These provide backward compatibility with the old AgentRegistry API
    # ============================================================================

    async def list_all(self, tenant_id: str | None = None, include_system_agents: bool = True) -> list[tuple[str, Agent]]:
        """
        List all agents as (id, agent) tuples for backward compatibility (tenant-aware).

        This loads all agents from the database, which can be expensive.
        Consider using list_active_agents() for just metadata.

        Args:
            tenant_id: Optional tenant ID for filtering
            include_system_agents: Whether to include system agents (default True)

        Returns:
            List of (agent_id, Agent) tuples accessible to tenant

        Raises:
            RuntimeError: If registry not initialized
        """
        if not self._initialized:
            raise RuntimeError("Registry not initialized. Call initialize() first.")

        agent_configs = await self.list_active_agents(tenant_id=tenant_id, include_system_agents=include_system_agents)
        if not agent_configs:
            return []

        sem = asyncio.Semaphore(10)

        async def load_one(cfg: AgentConfig) -> tuple[str, Agent] | None:
            async with sem:
                try:
                    agent = await self.get_agent_by_id(cfg.agent_id, use_cache=True)
                    return (cfg.agent_id, agent) if agent else None
                except Exception as e:
                    logger.error(f"Error loading agent {cfg.agent_id}: {e}")
                    return None

        loaded = await asyncio.gather(*(load_one(cfg) for cfg in agent_configs))
        return [item for item in loaded if item is not None]

    async def get_by_id(self, agent_id: str) -> Agent | None:
        """Legacy sync-style method name for get_agent_by_id."""
        return await self.get_agent_by_id(agent_id)

    async def get_by_name(self, agent_name: str) -> Agent | None:
        """Legacy sync-style method name for get_agent_by_name."""
        return await self.get_agent_by_name(agent_name)

    async def get(self, agent_name: str) -> Agent | None:
        """Legacy alias for get_by_name."""
        return await self.get_agent_by_name(agent_name)

    def get_id_by_name(self, agent_name: str) -> str | None:
        """
        Get agent ID by name (synchronous lookup from cache).

        This only checks the in-memory name cache, so it's fast but may
        be stale. For guaranteed fresh data, use get_agent_by_name().

        Args:
            agent_name: Name of the agent

        Returns:
            Agent ID or None if not in cache
        """
        return self._name_to_id_cache.get(agent_name)
