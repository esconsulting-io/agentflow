"""
Database-Backed Agent Registry - Single source of truth for agents.

Replaces the in-memory AgentRegistry with database queries.
All agent lookups go to the database, with optional caching for performance.

Caches are tenant-scoped: each tenant gets its own cache partition
to prevent cross-tenant data leakage.
"""

import asyncio
from collections import OrderedDict
import logging
import time
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_current_tenant, get_database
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
    5. Caches are tenant-scoped to prevent cross-tenant leakage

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
        # Tenant-keyed LRU caches: {tenant_key: {agent_id: (Agent, timestamp)}}
        self._cache: dict[str, OrderedDict[str, tuple[Agent, float]]] = {}
        self._cache_max_per_tenant = 100
        self._cache_ttl = cache_ttl
        # Tenant-keyed name-to-id mappings: {tenant_key: {name: agent_id}}
        self._name_to_id_cache: dict[str, dict[str, str]] = {}
        self._db = None
        self._llm_service = llm_service
        self._bootstrapped_tenants: set[str] = set()
        # Per-tenant locks so concurrent first-requests don't race the
        # bootstrap_tenant() upserts. Lazy-created on first access.
        self._tenant_init_locks: dict[str, asyncio.Lock] = {}

    def _tenant_key(self) -> str:
        """Get the current tenant key for cache scoping."""
        return get_current_tenant() or "_default"

    async def _ensure_tenant_initialized(self) -> None:
        """
        Lazily initialize name-to-id mappings for the current tenant.

        On first access for a tenant, runs the tenant bootstrap (idempotent
        system data sync) then queries the DB to populate the name->id cache.

        Concurrent first-requests for the same tenant are serialized by a
        per-tenant lock so bootstrap_tenant() runs exactly once.
        """
        tenant_key = self._tenant_key()
        if tenant_key in self._name_to_id_cache:
            return

        lock = self._tenant_init_locks.setdefault(tenant_key, asyncio.Lock())
        async with lock:
            # Re-check after acquiring — a sibling task may have completed init.
            if tenant_key in self._name_to_id_cache:
                return

            db = await get_database()
            if not db:
                raise RuntimeError("Database not configured. DatabaseBackedRegistry requires DATABASE_URL to be set.")

            if tenant_key not in self._bootstrapped_tenants:
                try:
                    from core.tenant_bootstrap import bootstrap_tenant

                    await bootstrap_tenant(db)
                    self._bootstrapped_tenants.add(tenant_key)
                except (ImportError, RuntimeError, ValueError, OSError) as e:
                    logger.warning(f"Tenant bootstrap failed for '{tenant_key}': {e}")

            try:
                agents = await db.list_agents()
                self._name_to_id_cache[tenant_key] = {}
                for agent in agents:
                    self._name_to_id_cache[tenant_key][agent.name] = agent.agent_id

                agent_count = len(self._name_to_id_cache[tenant_key])
                logger.info(f"Registry initialized for tenant '{tenant_key}' with {agent_count} agents")
            except Exception as e:
                logger.error(f"Failed to initialize registry for tenant '{tenant_key}': {e}")
                raise

    async def initialize(self) -> None:
        """
        Initialize registry by connecting to database for the current tenant.

        Must be called during application startup before using the registry.
        This pre-warms the cache for the startup tenant.

        Raises:
            RuntimeError: If database is not configured
        """
        self._db = await get_database()

        if not self._db:
            raise RuntimeError("Database not configured. DatabaseBackedRegistry requires DATABASE_URL to be set.")

        await self._ensure_tenant_initialized()

    def is_initialized(self) -> bool:
        """Check if registry has been initialized for the current tenant."""
        tenant_key = self._tenant_key()
        return tenant_key in self._name_to_id_cache

    async def get_agent_by_id(self, agent_id: str, use_cache: bool = True) -> Agent | None:
        """
        Get agent by ID, loading from database if needed.

        Args:
            agent_id: UUID of the agent
            use_cache: Whether to use cache (default True)

        Returns:
            Agent instance or None if not found

        Raises:
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()
        tenant_key = self._tenant_key()
        tenant_cache = self._cache.setdefault(tenant_key, OrderedDict())

        if use_cache and self._cache_ttl > 0 and agent_id in tenant_cache:
            agent, timestamp = tenant_cache[agent_id]
            if time.monotonic() - timestamp < self._cache_ttl:
                tenant_cache.move_to_end(agent_id)
                return agent
            del tenant_cache[agent_id]

        try:
            agent = await AgentFactory.create_from_db(agent_id, llm_service=self._llm_service)

            if self._cache_ttl > 0:
                if len(tenant_cache) >= self._cache_max_per_tenant:
                    tenant_cache.popitem(last=False)
                tenant_cache[agent_id] = (agent, time.monotonic())

            return agent

        except ValueError as e:
            logger.warning(f"Agent {agent_id} not found: {e}")
            return None
        except (ConnectionError, RuntimeError, OSError) as e:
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
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()
        tenant_key = self._tenant_key()
        tenant_name_cache = self._name_to_id_cache.get(tenant_key, {})

        # Look up agent_id from name cache
        agent_id = tenant_name_cache.get(name)

        if not agent_id:
            # Try database in case name cache is stale
            try:
                db = await get_database()
                agent_data = await db.get_agent_by_name(name)
                if agent_data:
                    agent_id = agent_data.agent_id
                    self._name_to_id_cache.setdefault(tenant_key, {})[name] = agent_id
                else:
                    logger.debug(f"Agent with name '{name}' not found in database")
                    return None
            except (ConnectionError, RuntimeError, OSError) as e:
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
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()

        try:
            db = await get_database()
            return await db.list_agents()
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.error(f"Error listing agents: {e}")
            return []

    async def list_active_agents(self, include_system_agents: bool = True) -> list[AgentConfig]:
        """
        List only active agents from database.

        In database-per-tenant architecture, all agents in the database belong to that tenant.
        No tenant filtering needed - the database IS the tenant.

        Args:
            include_system_agents: Whether to include system agents in results (default True)

        Returns:
            List of active agent configurations

        Raises:
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()

        db = await get_database()
        all_agents = await db.list_agents(limit=None, active_only=True)

        if include_system_agents:
            if not any(getattr(agent, "name", None) == MAIN_AGENT_NAME for agent in all_agents):
                raise RuntimeError(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive."
                )
            return all_agents

        return [agent for agent in all_agents if getattr(agent, "implementation_type", "system") != "system"]

    async def agent_exists(self, agent_id: str) -> bool:
        """
        Check if an agent exists in the database.

        Args:
            agent_id: UUID of the agent to check

        Returns:
            True if agent exists, False otherwise

        Raises:
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()

        try:
            db = await get_database()
            agent_data = await db.get_agent(agent_id)
            return agent_data is not None
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.error(f"Error checking agent existence {agent_id}: {e}")
            return False

    async def invalidate_cache(self, agent_id: str | None = None, global_invalidation: bool = False) -> None:
        """
        Invalidate cache for specific agent or all agents.

        By default, scoped to current tenant. Use global_invalidation=True
        to clear all tenants' caches.

        Args:
            agent_id: Specific agent to invalidate, or None for all in scope
            global_invalidation: If True, clear all tenants' caches
        """
        if global_invalidation:
            self._cache.clear()
            self._name_to_id_cache.clear()
            self._bootstrapped_tenants.clear()
            self._tenant_init_locks.clear()
            logger.info("Invalidated entire agent cache (all tenants)")
            return

        tenant_key = self._tenant_key()
        tenant_cache = self._cache.get(tenant_key, {})

        if agent_id:
            tenant_cache.pop(agent_id, None)
            await self.refresh_name_cache()
            logger.debug(f"Invalidated cache for agent {agent_id} (tenant: {tenant_key})")
        else:
            self._cache.pop(tenant_key, None)
            self._name_to_id_cache.pop(tenant_key, None)
            logger.info(f"Invalidated entire agent cache for tenant '{tenant_key}'")

    async def refresh_name_cache(self) -> None:
        """
        Refresh the name->id mapping cache from database for the current tenant.

        This should be called after agents are created, updated, or deleted.

        Raises:
            RuntimeError: If registry not initialized for current tenant
        """
        tenant_key = self._tenant_key()

        try:
            db = await get_database()
            agents = await db.list_agents()
            self._name_to_id_cache[tenant_key] = {}
            for agent in agents:
                self._name_to_id_cache[tenant_key][agent.name] = agent.agent_id
            logger.info(
                f"Refreshed name cache for tenant '{tenant_key}' with {len(self._name_to_id_cache[tenant_key])} agents"
            )
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.error(f"Error refreshing name cache: {e}")

    async def get_agent_count(self) -> int:
        """
        Get total count of agents in database.

        Returns:
            Number of agents

        Raises:
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()

        try:
            db = await get_database()
            return await db.count_agents()
        except (ConnectionError, RuntimeError, OSError) as e:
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
            RuntimeError: If registry not initialized for current tenant
        """
        await self._ensure_tenant_initialized()

        try:
            db = await get_database()
            return await db.search_agents(query, limit=limit)
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.error(f"Error searching agents: {e}")
            return []

    def get_cache_stats(self) -> dict[str, Any]:
        """
        Get statistics about the cache for the current tenant.

        Returns:
            Dictionary with cache statistics
        """
        tenant_key = self._tenant_key()
        tenant_cache = self._cache.get(tenant_key, {})
        tenant_name_cache = self._name_to_id_cache.get(tenant_key, {})

        total_cached = len(tenant_cache)
        expired_count = 0
        current_time = time.monotonic()

        for _agent_id, (_agent, timestamp) in tenant_cache.items():
            if current_time - timestamp >= self._cache_ttl:
                expired_count += 1

        return {
            "tenant": tenant_key,
            "total_cached": total_cached,
            "active_cached": total_cached - expired_count,
            "expired_cached": expired_count,
            "cache_ttl": self._cache_ttl,
            "cache_enabled": self._cache_ttl > 0,
            "name_cache_size": len(tenant_name_cache),
            "total_tenants_cached": len(self._cache),
        }

    async def clear_expired_cache(self) -> int:
        """
        Clear expired entries from cache for the current tenant.

        Returns:
            Number of expired entries removed
        """
        if self._cache_ttl == 0:
            return 0

        tenant_key = self._tenant_key()
        tenant_cache = self._cache.get(tenant_key, {})
        current_time = time.monotonic()
        expired = []

        for agent_id, (_agent, timestamp) in tenant_cache.items():
            if current_time - timestamp >= self._cache_ttl:
                expired.append(agent_id)

        for agent_id in expired:
            del tenant_cache[agent_id]

        if expired:
            logger.debug(f"Cleared {len(expired)} expired cache entries for tenant '{tenant_key}'")

        return len(expired)

    def set_llm_service(self, llm_service: Any) -> None:
        """
        Set or update the LLM service for agent creation.

        Args:
            llm_service: LLM service to inject into created agents
        """
        self._llm_service = llm_service
        logger.debug("Updated LLM service for registry")
