"""
Database-Backed Agent Registry - Single source of truth for agents.

Replaces the in-memory AgentRegistry with database queries.
All agent lookups go to the database, with optional caching for performance.

Caches are tenant-scoped: each tenant gets its own cache partition
to prevent cross-tenant data leakage.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
import logging
from time import monotonic
from typing import Any

from sqlalchemy import text

from config.settings import (
    AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED,
    AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED,
    MAIN_AGENT_NAME,
)
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory, AgentNotFoundError
from framework.agents.identity import is_main_agent
from framework.agents.registry_errors import (
    DATABASE_UNAVAILABLE_ERRORS,
    AgentRegistryUnavailable,
    TenantRegistryUnavailable,
)
from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
from framework.context.tool_context import ensure_request_cache
from framework.database.connection import get_current_tenant, get_database
from framework.extensions.catalog_exposure import exposed_tool_name_count
from framework.models.agent_models import AgentConfig
from framework.observability.tracing import start_span
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    get_active_sub_agent_child_ids,
    get_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    active_tool_authority,
    get_active_agent_tool_assignments,
)
from framework.utils.db_session import session_scope

logger = logging.getLogger(__name__)

_DATABASE_UNAVAILABLE_ERRORS = DATABASE_UNAVAILABLE_ERRORS


@dataclass(frozen=True)
class AgentDisplayNameRecord:
    id: str
    name: str
    label: str | None


@dataclass(frozen=True)
class AgentBatchLoadResult:
    """Set-wise agent hydration result with isolated per-agent failures."""

    agents_by_id: Mapping[str, Agent | None]
    errors_by_id: Mapping[str, BaseException]
    # Client-facing counts: policy-hidden tools are excluded, exactly as the
    # per-agent config and sub-agent listings expose their assignment IDs.
    visible_tool_counts_by_agent_id: Mapping[str, int]


@dataclass(frozen=True)
class _AgentAuthoritySnapshot:
    """One request's live authority reads, shared across cached agent trees."""

    tool_assignments_by_agent_id: Mapping[str, ActiveAgentToolAssignments]
    relationships_by_parent_id: Mapping[str, tuple[ActiveSubAgentRelationship, ...]]


def _is_exact_non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _cached_agent_id(agent: Any) -> str | None:
    for value in (
        getattr(agent, "_db_agent_id", None),
        getattr(getattr(agent, "config", None), "id", None),
        getattr(agent, "id", None),
    ):
        if _is_exact_non_empty_string(value):
            return value
    return None


def _cached_agent_tree(root: Agent) -> dict[str, Agent]:
    """Return already-built root/child runtimes keyed by their DB IDs."""
    tree: dict[str, Agent] = {}
    pending = [root]
    while pending:
        agent = pending.pop()
        agent_id = _cached_agent_id(agent)
        if agent_id is None or agent_id in tree:
            continue
        tree[agent_id] = agent
        pending.extend(agent.sub_agents.values())
    return tree


def _cached_agent_authority_is_current(
    agent: Agent,
    live_assignment: ActiveAgentToolAssignments | None,
    live_relationships: tuple[ActiveSubAgentRelationship, ...],
) -> bool:
    """True when a cached runtime still matches the live DB authority snapshot."""
    if live_assignment is None:
        return False
    if getattr(agent, "_active_agent_updated_at", None) != live_assignment.agent_updated_at:
        return False
    names, fingerprints = active_tool_authority(live_assignment)
    return (
        agent._active_tool_assignment_names == names
        and agent._active_tool_policy_fingerprints == fingerprints
        and agent._active_sub_agent_fingerprints
        == {relationship.child_id: relationship.fingerprint for relationship in live_relationships}
    )


async def _cached_agent_integration_availability_is_current(
    agent: Agent,
    live_assignment: ActiveAgentToolAssignments | None,
    live_relationships: tuple[ActiveSubAgentRelationship, ...],
) -> bool:
    """Validate live integration-gated surfaces on a cache hit.

    Local invalidation is only an optimization. This small live check keeps a
    cache on another API replica from retaining a tool or child agent after an
    integration credential is revoked elsewhere.
    """
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED or live_assignment is None:
        return True

    from framework.integrations.availability import filter_required_integration_tools

    dependent_tools = getattr(agent, "_integration_dependent_tools", ())
    dependent_tool_names = frozenset(tool.name for tool in dependent_tools)
    cached_available_tool_names = getattr(agent, "_active_available_tool_names", frozenset())
    if dependent_tool_names:
        # The caller already compared live assignment/catalog fingerprints.
        # Reuse those validated definitions and check only mutable integration
        # state. Reconstructing tools here reopens a catalog session per tool
        # and mutates the shared cached agent even when validation fails.
        available_tools = await filter_required_integration_tools(list(dependent_tools), tenant_id=get_current_tenant())
        current_available = frozenset(tool.name for tool in available_tools)
        if current_available & dependent_tool_names != (cached_available_tool_names & dependent_tool_names):
            return False

    available_relationships = await AgentFactory._filter_available_sub_agents(
        agent,
        [(relationship.child_id, relationship.child_name) for relationship in live_relationships],
    )
    return frozenset(child_id for child_id, _child_name in available_relationships) == getattr(
        agent,
        "_active_available_sub_agent_ids",
        frozenset(),
    )


class DatabaseBackedRegistry:
    """
    Registry that loads agents from database on-demand.

    Key differences from old registry:
    1. No in-memory storage of agents (except cache)
    2. All lookups go to database
    3. DB-validated construction cache: cached agents are reused only while
       their root/child agent versions, active-tool assignments, and
       parent-child relationships still match the DB
    4. No registration method (agents are created via migrations/API)
    5. Caches are tenant-scoped to prevent cross-tenant leakage

    Caching can be disabled entirely with ``cache_enabled=False``.

    Local invalidation accelerates convergence after writes, but cache hits
    validate tool policy and parent-child execution authority against the DB
    so correctness never depends on which replica handled the mutation.
    """

    def __init__(self, cache_enabled: bool = True, llm_service: Any = None):
        """
        Initialize registry.

        Args:
            cache_enabled: Whether to cache constructed agents (default True).
                Set to False to rebuild every agent on every request.
            llm_service: Optional LLM service to inject into created agents
        """
        # Tenant-keyed LRU caches: {tenant_key: {agent_id: Agent}}.
        # Local invalidation is an accelerator; cache hits revalidate the
        # construction inputs that affect execution and agent configuration.
        self._cache: dict[str, OrderedDict[str, Agent]] = {}
        self._cache_max_per_tenant = 100
        self._cache_enabled = cache_enabled
        # Tenant-keyed name-to-id mappings: {tenant_key: {name: agent_id}}
        self._name_to_id_cache: dict[str, dict[str, str]] = {}
        self._db = None
        self._llm_service = llm_service
        self._bootstrapped_tenants: set[str] = set()
        self._bootstrap_deferred_tenants: set[str] = set()
        self._bootstrap_retry_after: dict[str, float] = {}
        # Per-tenant locks so concurrent first-requests don't race the
        # bootstrap_tenant() upserts. Lazy-created on first access.
        self._tenant_init_locks: dict[str, asyncio.Lock] = {}

    def _tenant_key(self) -> str:
        """Get the current tenant key for cache scoping."""
        return get_current_tenant() or "_default"

    def cached_performance_stats(self, agent_id: str) -> dict[str, Any] | None:
        """Inspect process-local statistics without loading or validating a runtime."""
        agent = self._cache.get(self._tenant_key(), {}).get(agent_id)
        return agent.get_performance_stats() if agent is not None else None

    def _cache_agent_name(self, tenant_key: str, agent: Any) -> None:
        name = getattr(agent, "name", None)
        agent_id = getattr(agent, "id", None)
        if not _is_exact_non_empty_string(name) or not _is_exact_non_empty_string(agent_id):
            logger.warning(f"Skipping invalid agent row while building registry cache for tenant '{tenant_key}'")
            return
        self._name_to_id_cache.setdefault(tenant_key, {})[name] = agent_id

    def _enforce_bootstrap_retry_backoff(self, tenant_key: str) -> None:
        """Fail fast while a deferred tenant bootstrap is cooling down."""
        if tenant_key not in self._bootstrap_deferred_tenants:
            return
        if monotonic() >= self._bootstrap_retry_after.get(tenant_key, 0.0):
            return

        raise TenantBootstrapDeferred(tenant_key)

    def _defer_tenant_bootstrap(self, tenant_key: str) -> None:
        """Record one tenant's catalog contention and start its retry cooldown."""
        self._bootstrap_deferred_tenants.add(tenant_key)
        self._bootstrap_retry_after[tenant_key] = monotonic() + TenantBootstrapDeferred.retry_after_seconds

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

        First access loads the name-to-ID cache from the database. Runtime
        catalog sync, when enabled, runs before the load. Concurrent first
        requests for the same tenant share the initialization lock.
        """
        tenant_key = self._tenant_key()
        self._enforce_bootstrap_retry_backoff(tenant_key)
        if tenant_key in self._name_to_id_cache and tenant_key not in self._bootstrap_deferred_tenants:
            return

        lock = self._tenant_init_locks.setdefault(tenant_key, asyncio.Lock())
        async with lock:
            self._enforce_bootstrap_retry_backoff(tenant_key)
            # Re-check after acquiring — a sibling task may have completed init.
            if tenant_key in self._name_to_id_cache and tenant_key not in self._bootstrap_deferred_tenants:
                return

            db = await self._require_database(
                operation="initialize_tenant",
                message="Agent registry tenant initialization failed because the database is unavailable.",
                tenant_initialization=True,
            )

            if AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED and tenant_key not in self._bootstrapped_tenants:
                from framework.bootstrap.tenant_bootstrap import (
                    TenantBootstrapError,
                    bootstrap_tenant,
                )

                try:
                    bootstrap_result = await bootstrap_tenant(db)
                    if bootstrap_result.deferred:
                        self._defer_tenant_bootstrap(tenant_key)
                        raise TenantBootstrapDeferred(tenant_key)
                    else:
                        self._bootstrap_deferred_tenants.discard(tenant_key)
                        self._bootstrap_retry_after.pop(tenant_key, None)
                        self._bootstrapped_tenants.add(tenant_key)
                except TenantBootstrapDeferred:
                    raise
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
                if not AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED and not any(is_main_agent(agent) for agent in agents):
                    raise TenantRegistryUnavailable(
                        f"Tenant catalog is missing active '{MAIN_AGENT_NAME}'. Run the managed catalog sync.",
                        tenant_key=tenant_key,
                        operation="load_agent_names",
                    )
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

    async def ensure_tenant_ready(self) -> None:
        """Load the tenant registry, honoring any deferred runtime bootstrap.

        Metadata reads that bypass the registry call this before opening their
        own lease. Once the tenant is initialized it is an in-memory check.
        """
        await self._ensure_tenant_initialized()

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

    async def get_agents_by_id(
        self,
        agent_ids: Collection[str],
        use_cache: bool = True,
        *,
        include_tool_assignments: bool = False,
        exclude_active_sub_agents: bool = False,
    ) -> AgentBatchLoadResult:
        """Load agents while validating all warm cache entries set-wise.

        The returned mappings isolate failures by agent ID so list callers can
        preserve their best-effort response behavior. ``include_tool_assignments``
        exposes counts from the same live snapshot used for cache validation to
        callers that need assignment-derived response fields. ``exclude_active_sub_agents``
        filters requested child IDs from the load without an endpoint-owned
        relationship query.
        """
        ensure_request_cache()
        requested_ids = tuple(dict.fromkeys(agent_ids))
        valid_ids = tuple(agent_id for agent_id in requested_ids if _is_exact_non_empty_string(agent_id))
        tenant_key = self._tenant_key()
        tenant_cache = self._cache.setdefault(tenant_key, OrderedDict())

        cached_agents: dict[str, Agent] = {}
        cached_trees: dict[str, dict[str, Agent]] = {}
        relationship_parent_ids = set(valid_ids) if exclude_active_sub_agents else set()
        if use_cache and self._cache_enabled:
            for agent_id in valid_ids:
                cached_agent = tenant_cache.get(agent_id)
                if cached_agent is None or _cached_agent_id(cached_agent) != agent_id:
                    continue
                cached_agents[agent_id] = cached_agent
                cached_tree = _cached_agent_tree(cached_agent)
                cached_trees[agent_id] = cached_tree
                relationship_parent_ids.update(cached_tree)

        relationships_by_parent_id: dict[str, tuple[ActiveSubAgentRelationship, ...]] = {}
        tool_assignments_by_agent_id: dict[str, ActiveAgentToolAssignments] = {}
        batch_authority_invalid = False
        tool_assignments_invalid = False
        selected_ids = valid_ids
        if relationship_parent_ids or include_tool_assignments:
            try:
                db = await self._require_database(
                    operation="get_agents_by_id",
                    message="Agent registry could not load the requested agent list.",
                )
                async with session_scope(db, None) as authority_session:
                    if relationship_parent_ids:
                        try:
                            relationships_by_parent_id = await get_active_sub_agent_relationships(
                                db,
                                relationship_parent_ids,
                                session=authority_session,
                            )
                        except ValueError:
                            batch_authority_invalid = True
                            logger.warning(
                                "Falling back to per-agent relationship authority validation because the batch "
                                "snapshot contains malformed metadata"
                            )

                    if exclude_active_sub_agents:
                        active_child_ids = await get_active_sub_agent_child_ids(
                            db,
                            session=authority_session,
                        )
                        selected_ids = tuple(agent_id for agent_id in valid_ids if agent_id not in active_child_ids)

                    selected_tree_ids = {
                        tree_id for agent_id in selected_ids for tree_id in cached_trees.get(agent_id, {})
                    }
                    tool_agent_ids = selected_tree_ids | (set(selected_ids) if include_tool_assignments else set())
                    if tool_agent_ids:
                        try:
                            tool_assignments_by_agent_id = await get_active_agent_tool_assignments(
                                db,
                                tool_agent_ids,
                                session=authority_session,
                            )
                        except ValueError:
                            batch_authority_invalid = True
                            tool_assignments_invalid = True
                            logger.warning(
                                "Falling back to per-agent tool authority validation because the batch snapshot "
                                "contains malformed metadata"
                            )
            except AgentRegistryUnavailable:
                raise
            except _DATABASE_UNAVAILABLE_ERRORS as exc:
                raise AgentRegistryUnavailable(
                    "Agent registry could not load the requested agent list authority.",
                    tenant_key=tenant_key,
                    operation="get_agents_by_id",
                ) from exc

        authority_snapshot = _AgentAuthoritySnapshot(
            tool_assignments_by_agent_id=tool_assignments_by_agent_id,
            relationships_by_parent_id=relationships_by_parent_id,
        )
        loaded_agents = await asyncio.gather(
            *(
                self._get_agent_by_id(
                    agent_id,
                    use_cache=use_cache,
                    authority_snapshot=(
                        authority_snapshot if agent_id in cached_agents and not batch_authority_invalid else None
                    ),
                    expected_cached_agent=cached_agents.get(agent_id),
                )
                for agent_id in selected_ids
            ),
            return_exceptions=True,
        )

        agents_by_id: dict[str, Agent | None] = {
            agent_id: None for agent_id in requested_ids if not _is_exact_non_empty_string(agent_id)
        }
        errors_by_id: dict[str, BaseException] = {}
        for agent_id, loaded_agent in zip(selected_ids, loaded_agents, strict=True):
            if isinstance(loaded_agent, BaseException):
                errors_by_id[agent_id] = loaded_agent
            else:
                agents_by_id[agent_id] = loaded_agent

        if include_tool_assignments:
            if tool_assignments_invalid:
                visible_tool_counts_by_agent_id = {
                    agent_id: exposed_tool_name_count(agent._active_tool_assignment_names)
                    for agent_id, agent in agents_by_id.items()
                    if agent is not None
                }
            else:
                visible_tool_counts_by_agent_id = {
                    agent_id: exposed_tool_name_count(assignments.tool_names)
                    for agent_id, assignments in tool_assignments_by_agent_id.items()
                }
        else:
            visible_tool_counts_by_agent_id = {}

        return AgentBatchLoadResult(
            agents_by_id=agents_by_id,
            errors_by_id=errors_by_id,
            visible_tool_counts_by_agent_id=visible_tool_counts_by_agent_id,
        )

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
        return await self._get_agent_by_id(agent_id, use_cache=use_cache)

    async def _get_agent_by_id(
        self,
        agent_id: str,
        *,
        use_cache: bool,
        authority_snapshot: _AgentAuthoritySnapshot | None = None,
        expected_cached_agent: Agent | None = None,
    ) -> Agent | None:
        if not _is_exact_non_empty_string(agent_id):
            logger.debug("Rejecting malformed agent id lookup")
            return None

        tenant_key = self._tenant_key()
        tenant_cache = self._cache.setdefault(tenant_key, OrderedDict())
        try:
            if use_cache and self._cache_enabled and agent_id in tenant_cache:
                cached_agent = tenant_cache[agent_id]
                if _cached_agent_id(cached_agent) == agent_id:
                    cached_tree = _cached_agent_tree(cached_agent)
                    if authority_snapshot is not None and cached_agent is expected_cached_agent:
                        live_tools = authority_snapshot.tool_assignments_by_agent_id
                        live_relationships = authority_snapshot.relationships_by_parent_id
                    else:
                        db = await self._require_database(
                            operation="validate_cached_agent_tools",
                            message="Agent registry could not validate the requested agent's tool assignments.",
                            agent_id=agent_id,
                        )
                        async with session_scope(db, None) as authority_session:
                            live_tools = await get_active_agent_tool_assignments(
                                db, cached_tree.keys(), session=authority_session
                            )
                            live_relationships = await get_active_sub_agent_relationships(
                                db, cached_tree.keys(), session=authority_session
                            )

                    cache_is_current = True
                    for child_id, child in cached_tree.items():
                        live_assignment = live_tools.get(child_id)
                        live_child_relationships = live_relationships.get(child_id, ())
                        if not _cached_agent_authority_is_current(
                            child,
                            live_assignment,
                            live_child_relationships,
                        ) or not await _cached_agent_integration_availability_is_current(
                            child,
                            live_assignment,
                            live_child_relationships,
                        ):
                            cache_is_current = False
                            break
                    if (
                        self._cache.get(tenant_key) is not tenant_cache
                        or tenant_cache.get(agent_id) is not cached_agent
                    ):
                        logger.debug(
                            f"Rebuilding cached agent {agent_id} because it was invalidated during authority "
                            f"validation (tenant: {tenant_key})"
                        )
                    elif cache_is_current:
                        tenant_cache.move_to_end(agent_id)
                        return cached_agent
                    else:
                        tenant_cache.pop(agent_id, None)
                        logger.debug(
                            f"Rebuilding cached agent {agent_id} because runtime authority changed "
                            f"(tenant: {tenant_key})"
                        )
                else:
                    logger.warning(
                        f"Dropping stale agent cache entry for tenant '{tenant_key}': "
                        f"key '{agent_id}' held agent id '{_cached_agent_id(cached_agent)}'"
                    )
                    tenant_cache.pop(agent_id, None)

            # Bootstrap and load names once per tenant before building runtimes.
            if tenant_key not in self._name_to_id_cache:
                await self._ensure_tenant_initialized()
            await self._require_database(
                operation="get_agent_by_id",
                message="Agent registry could not load the requested agent.",
                agent_id=agent_id,
            )

            if use_cache and self._cache_enabled:
                tenant_cache = self._cache.setdefault(tenant_key, OrderedDict())
            with start_span("agent.registry.build_runtime"):
                agent = await AgentFactory.create_from_db(agent_id, llm_service=self._llm_service)
            if _cached_agent_id(agent) != agent_id:
                raise AgentRegistryUnavailable(
                    "Agent registry built an agent with a mismatched id.",
                    tenant_key=tenant_key,
                    operation="get_agent_by_id",
                    agent_id=agent_id,
                )

            if use_cache and self._cache_enabled and self._cache.get(tenant_key) is tenant_cache:
                if len(tenant_cache) >= self._cache_max_per_tenant:
                    tenant_cache.popitem(last=False)
                tenant_cache[agent_id] = agent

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
        except TenantBootstrapDeferred:
            raise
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

        tenant_key = self._tenant_key()
        tenant_name_cache = self._name_to_id_cache.get(tenant_key, {})

        await self._ensure_tenant_initialized()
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
            return None
        if getattr(agent, "name", None) != name:
            logger.warning(
                f"Dropping stale name cache entry for tenant '{tenant_key}': "
                f"'{name}' mapped to agent '{agent_id}' named '{getattr(agent, 'name', None)}'"
            )
            tenant_name_cache.pop(name, None)
            return None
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
            if not any(is_main_agent(agent) for agent in all_agents):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive."
                    f" Tenant '{self._tenant_key()}' is not ready.",
                    tenant_key=self._tenant_key(),
                    operation="list_active_agents",
                )
            return all_agents

        return [agent for agent in all_agents if not agent.is_system_agent]

    async def list_active_agent_display_names(
        self, *, agent_id: str | None = None, session=None
    ) -> list[AgentDisplayNameRecord]:
        """Read labels without hydrating runtime configuration or unrelated agents."""
        await self._ensure_tenant_initialized()
        db = await self._require_database(
            operation="list_active_agents", message="Agent registry could not list active agents."
        )
        try:
            async with session_scope(db, session) as scoped:
                agent_filter = "AND a.id = :agent_id " if agent_id is not None else ""
                if agent_id is not None and "\x00" in agent_id:
                    # PostgreSQL text cannot hold NUL: no agent matches, and binding it fails the read.
                    agent_filter = "AND false "
                result = await scoped.execute(
                    text(
                        "WITH readiness AS (SELECT EXISTS (SELECT 1 FROM agents "
                        "WHERE name = :main_name AND is_active = true) AS main_active) "
                        "SELECT readiness.main_active, a.id, a.name, a.extra_metadata->'label' AS label "
                        "FROM readiness LEFT JOIN agents a ON a.is_active = true "
                        f"{agent_filter}ORDER BY a.updated_at DESC"
                    ),
                    {"main_name": MAIN_AGENT_NAME, "agent_id": agent_id},
                )
                rows = result.mappings().all()
        except _DATABASE_UNAVAILABLE_ERRORS as exc:
            raise AgentRegistryUnavailable(
                "Agent registry could not list active agents.",
                tenant_key=self._tenant_key(),
                operation="list_active_agents",
            ) from exc
        if not rows[0]["main_active"]:
            raise AgentRegistryUnavailable(
                f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive."
                f" Tenant '{self._tenant_key()}' is not ready.",
                tenant_key=self._tenant_key(),
                operation="list_active_agents",
            )
        records = []
        for row in rows:
            if row["id"] is None:
                continue
            if row["label"] is not None and not isinstance(row["label"], str):
                raise ValueError(f"Agent '{row['id']}' label must be a string or null")
            records.append(AgentDisplayNameRecord(row["id"], row["name"], row["label"]))
        return records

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
            self._bootstrap_deferred_tenants.clear()
            self._bootstrap_retry_after.clear()
            self._tenant_init_locks.clear()
            logger.info("Invalidated entire agent cache (all tenants)")
            return

        tenant_key = self._tenant_key()
        tenant_cache = self._cache.get(tenant_key, {})

        if agent_id:
            tenant_cache.pop(agent_id, None)
            self._name_to_id_cache.pop(tenant_key, None)
            logger.debug(f"Invalidated cache for agent {agent_id} (tenant: {tenant_key})")
        else:
            self._cache.pop(tenant_key, None)
            self._name_to_id_cache.pop(tenant_key, None)
            logger.info(f"Invalidated entire agent cache for tenant '{tenant_key}'")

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
