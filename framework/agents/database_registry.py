"""
Database-Backed Agent Registry - Single source of truth for agents.

Replaces the in-memory AgentRegistry with database queries.
All agent lookups go to the database, with optional caching for performance.

Caches are tenant-scoped: each tenant gets its own cache partition
to prevent cross-tenant data leakage.
"""

import asyncio
from collections import OrderedDict
from datetime import datetime
import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from config.settings import MAIN_AGENT_NAME
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory, AgentNotFoundError
from framework.agents.registry_errors import AgentRegistryUnavailable, TenantRegistryUnavailable
from framework.database.connection import get_current_tenant, get_database
from framework.models.agent_models import AgentConfig

logger = logging.getLogger(__name__)

_DATABASE_UNAVAILABLE_ERRORS = (ConnectionError, RuntimeError, OSError, SQLAlchemyError)


def _is_exact_non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


class DatabaseBackedRegistry:
    """
    Registry that loads agents from database on-demand.

    Key differences from old registry:
    1. No in-memory storage of agents (except cache)
    2. All lookups go to database
    3. Change-driven cache: a cached agent is reused until its row's
       ``updated_at`` changes, not until a wall-clock timer expires
    4. No registration method (agents are created via migrations/API)
    5. Caches are tenant-scoped to prevent cross-tenant leakage

    Caching can be disabled entirely with ``cache_enabled=False``.

    A cache hit costs a single primary-key ``get_agent`` row read to
    compare ``updated_at``; only a real config change pays the recursive
    ``create_from_db`` rebuild (sub-agent + KB + approval queries). A
    blind time-TTL instead forced that full rebuild on the request hot
    path every TTL window even when nothing had changed.
    """

    def __init__(self, cache_enabled: bool = True, llm_service: Any = None):
        """
        Initialize registry.

        Args:
            cache_enabled: Whether to cache constructed agents (default True).
                Set to False to rebuild every agent on every request.
            llm_service: Optional LLM service to inject into created agents
        """
        # Tenant-keyed LRU caches: {tenant_key: {agent_id: (Agent, updated_at)}}
        # ``updated_at`` is the agent row's value at build time; the cached
        # agent is reused until the live row's ``updated_at`` differs.
        self._cache: dict[str, OrderedDict[str, tuple[Agent, datetime | None]]] = {}
        self._cache_max_per_tenant = 100
        self._cache_enabled = cache_enabled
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

    def _cache_agent_name(self, tenant_key: str, agent: Any) -> None:
        name = getattr(agent, "name", None)
        agent_id = getattr(agent, "id", None)
        if not _is_exact_non_empty_string(name) or not _is_exact_non_empty_string(agent_id):
            logger.warning(f"Skipping invalid agent row while building registry cache for tenant '{tenant_key}'")
            return
        self._name_to_id_cache.setdefault(tenant_key, {})[name] = agent_id

    async def _require_database(
        self,
        *,
        operation: str,
        message: str,
        tenant_initialization: bool = False,
        agent_id: str | None = None,
        agent_name: str | None = None,
    ) -> Any:
        error_cls = TenantRegistryUnavailable if tenant_initialization else AgentRegistryUnavailable
        try:
            db = await get_database()
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            raise error_cls(
                message,
                tenant_key=self._tenant_key(),
                operation=operation,
                agent_id=agent_id,
                agent_name=agent_name,
            ) from exc
        if not db:
            raise error_cls(
                message,
                tenant_key=self._tenant_key(),
                operation=operation,
                agent_id=agent_id,
                agent_name=agent_name,
            )
        return db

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

            db = await self._require_database(
                operation="initialize_tenant",
                message="Agent registry tenant initialization failed because the database is unavailable.",
                tenant_initialization=True,
            )

            if tenant_key not in self._bootstrapped_tenants:
                from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant

                try:
                    await bootstrap_tenant(db)
                    self._bootstrapped_tenants.add(tenant_key)
                except TenantBootstrapError as exc:
                    logger.error(f"Tenant bootstrap failed fatally for '{tenant_key}'")
                    raise TenantRegistryUnavailable(
                        str(exc),
                        tenant_key=tenant_key,
                        operation="bootstrap_tenant",
                    ) from exc
                except _DATABASE_UNAVAILABLE_ERRORS as exc:
                    logger.error(f"Tenant bootstrap failed unexpectedly for '{tenant_key}': {exc}")
                    raise TenantRegistryUnavailable(
                        "Agent registry tenant initialization failed during tenant bootstrap.",
                        tenant_key=tenant_key,
                        operation="bootstrap_tenant",
                    ) from exc

            try:
                agents = await db.list_agents(limit=None)
                self._name_to_id_cache[tenant_key] = {}
                for agent in agents:
                    self._cache_agent_name(tenant_key, agent)

                agent_count = len(self._name_to_id_cache[tenant_key])
                logger.info(f"Registry initialized for tenant '{tenant_key}' with {agent_count} agents")
            except _DATABASE_UNAVAILABLE_ERRORS as exc:
                logger.error(f"Failed to initialize registry for tenant '{tenant_key}': {exc}")
                raise TenantRegistryUnavailable(
                    "Agent registry tenant initialization failed while loading agent names.",
                    tenant_key=tenant_key,
                    operation="load_agent_names",
                ) from exc

    async def initialize(self) -> None:
        """
        Initialize registry by connecting to database for the current tenant.

        Must be called during application startup before using the registry.
        This pre-warms the cache for the startup tenant.

        Raises:
            TenantRegistryUnavailable: If database is unavailable or not configured
        """
        self._db = await self._require_database(
            operation="initialize",
            message="Agent registry initialization failed because the database is unavailable.",
            tenant_initialization=True,
        )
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
            AgentRegistryUnavailable: If registry infrastructure cannot build the agent
        """
        await self._ensure_tenant_initialized()
        tenant_key = self._tenant_key()
        tenant_cache = self._cache.setdefault(tenant_key, OrderedDict())
        db = await self._require_database(
            operation="get_agent_by_id",
            message="Agent registry could not load the requested agent.",
            agent_id=agent_id,
        )

        try:
            if use_cache and self._cache_enabled and agent_id in tenant_cache:
                # One PK row read decides freshness. The expensive recursive
                # rebuild only runs on a real config change. Sub-agent/KB
                # composition changes are still caught because the API write
                # paths call ``invalidate_cache`` for the affected parent and
                # child — this only replaces the blind wall-clock TTL.
                cached_agent, cached_updated_at = tenant_cache[agent_id]
                current = await db.get_agent(agent_id)
                if current is None:
                    del tenant_cache[agent_id]
                    logger.warning(f"Agent {agent_id} not found: row no longer exists")
                    return None
                # Legacy/test rows can have ``updated_at`` unset. ``None ==
                # None`` is still a valid cache hit until a later write
                # populates the column and invalidates this entry.
                if current.updated_at == cached_updated_at:
                    tenant_cache.move_to_end(agent_id)
                    return cached_agent
                del tenant_cache[agent_id]

            agent = await AgentFactory.create_from_db(agent_id, llm_service=self._llm_service)

            if self._cache_enabled:
                if len(tenant_cache) >= self._cache_max_per_tenant:
                    tenant_cache.popitem(last=False)
                # ``agent.config.updated_at`` is the row value the factory
                # just built from (carried through AgentConfig.merge), so no
                # extra round-trip is needed to record the build version.
                tenant_cache[agent_id] = (agent, agent.config.updated_at)

            return agent

        except AgentNotFoundError as e:
            logger.warning(f"Agent {agent_id} not found: {e}")
            return None
        except ValueError as exc:
            logger.error(f"Error building agent {agent_id}: {exc}")
            raise AgentRegistryUnavailable(
                "Agent registry could not build the requested agent.",
                tenant_key=tenant_key,
                operation="get_agent_by_id",
                agent_id=agent_id,
            ) from exc
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            logger.error(f"Error loading agent {agent_id}: {exc}")
            raise AgentRegistryUnavailable(
                "Agent registry could not load the requested agent.",
                tenant_key=tenant_key,
                operation="get_agent_by_id",
                agent_id=agent_id,
            ) from exc

    async def get_agent_by_name(self, name: str, use_cache: bool = True) -> Agent | None:
        """
        Get agent by name.

        Args:
            name: Agent name
            use_cache: Whether to use cache (default True)

        Returns:
            Agent instance or None if not found

        Raises:
            AgentRegistryUnavailable: If registry infrastructure cannot look up the agent
        """
        if not _is_exact_non_empty_string(name):
            logger.debug("Rejecting malformed agent name lookup")
            return None

        await self._ensure_tenant_initialized()
        tenant_key = self._tenant_key()
        tenant_name_cache = self._name_to_id_cache.get(tenant_key, {})

        # Look up agent_id from name cache
        agent_id = tenant_name_cache.get(name)

        if not agent_id:
            # Try database in case name cache is stale
            db = await self._require_database(
                operation="get_agent_by_name",
                message="Agent registry could not look up the requested agent name.",
                agent_name=name,
            )
            try:
                agent_data = await db.get_agent_by_name(name)
            except _DATABASE_UNAVAILABLE_ERRORS as exc:
                logger.error(f"Error looking up agent by name '{name}': {exc}")
                raise AgentRegistryUnavailable(
                    "Agent registry could not look up the requested agent name.",
                    tenant_key=tenant_key,
                    operation="get_agent_by_name",
                    agent_name=name,
                ) from exc

            if agent_data:
                agent_id = getattr(agent_data, "id", None)
                if not _is_exact_non_empty_string(agent_id):
                    raise AgentRegistryUnavailable(
                        "Agent registry found an agent row without a valid id.",
                        tenant_key=tenant_key,
                        operation="get_agent_by_name",
                        agent_name=name,
                    )
                self._name_to_id_cache.setdefault(tenant_key, {})[name] = agent_id
            else:
                logger.debug(f"Agent with name '{name}' not found in database")
                return None

        # Now get by ID
        agent = await self.get_agent_by_id(agent_id, use_cache=use_cache)
        if agent is None:
            tenant_name_cache.pop(name, None)
        return agent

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
            AgentRegistryUnavailable: If registry infrastructure cannot load active agents
        """
        await self._ensure_tenant_initialized()

        db = await self._require_database(
            operation="list_active_agents",
            message="Agent registry could not list active agents.",
        )
        try:
            all_agents = await db.list_agents(limit=None, active_only=True)
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            raise AgentRegistryUnavailable(
                "Agent registry could not list active agents.",
                tenant_key=self._tenant_key(),
                operation="list_active_agents",
            ) from exc

        if include_system_agents:
            if not any(getattr(agent, "name", None) == MAIN_AGENT_NAME for agent in all_agents):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive."
                    f" Tenant '{self._tenant_key()}' is not ready.",
                    tenant_key=self._tenant_key(),
                    operation="list_active_agents",
                )
            return all_agents

        return [agent for agent in all_agents if not agent.is_system_agent]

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
            if tenant_key in self._name_to_id_cache:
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
            AgentRegistryUnavailable: If registry infrastructure cannot refresh the cache
        """
        tenant_key = self._tenant_key()
        db = await self._require_database(
            operation="refresh_name_cache",
            message="Agent registry could not refresh the agent name cache.",
        )

        try:
            agents = await db.list_agents(limit=None)
            self._name_to_id_cache[tenant_key] = {}
            for agent in agents:
                self._cache_agent_name(tenant_key, agent)
            logger.info(
                f"Refreshed name cache for tenant '{tenant_key}' with {len(self._name_to_id_cache[tenant_key])} agents"
            )
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            logger.error(f"Error refreshing name cache: {exc}")
            raise AgentRegistryUnavailable(
                "Agent registry could not refresh the agent name cache.",
                tenant_key=tenant_key,
                operation="refresh_name_cache",
            ) from exc

    async def get_agent_count(self) -> int:
        """
        Get total count of agents in database.

        Returns:
            Number of agents

        Raises:
            AgentRegistryUnavailable: If registry infrastructure cannot count agents
        """
        await self._ensure_tenant_initialized()

        db = await self._require_database(
            operation="get_agent_count",
            message="Agent registry could not count agents.",
        )
        try:
            return await db.count_agents()
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            logger.error(f"Error getting agent count: {exc}")
            raise AgentRegistryUnavailable(
                "Agent registry could not count agents.",
                tenant_key=self._tenant_key(),
                operation="get_agent_count",
            ) from exc

    async def search_agents(self, query: str, limit: int = 20) -> list[AgentConfig]:
        """
        Search agents by name or description.

        Args:
            query: Search query string
            limit: Maximum number of results

        Returns:
            List of matching agent configurations

        Raises:
            AgentRegistryUnavailable: If registry infrastructure cannot search agents
        """
        await self._ensure_tenant_initialized()

        db = await self._require_database(
            operation="search_agents",
            message="Agent registry could not search agents.",
        )
        try:
            return await db.search_agents(query, limit=limit)
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            logger.error(f"Error searching agents: {exc}")
            raise AgentRegistryUnavailable(
                "Agent registry could not search agents.",
                tenant_key=self._tenant_key(),
                operation="search_agents",
            ) from exc

    def get_cache_stats(self) -> dict[str, Any]:
        """
        Get statistics about the cache for the current tenant.

        Returns:
            Dictionary with cache statistics
        """
        tenant_key = self._tenant_key()
        tenant_cache = self._cache.get(tenant_key, {})
        tenant_name_cache = self._name_to_id_cache.get(tenant_key, {})

        return {
            "tenant": tenant_key,
            "total_cached": len(tenant_cache),
            "cache_enabled": self._cache_enabled,
            "name_cache_size": len(tenant_name_cache),
            "total_tenants_cached": len(self._cache),
        }

    def set_llm_service(self, llm_service: Any) -> None:
        """
        Set or update the LLM service for agent creation.

        Args:
            llm_service: LLM service to inject into created agents
        """
        self._llm_service = llm_service
        logger.debug("Updated LLM service for registry")
