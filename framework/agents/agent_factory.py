"""
Agent Factory - Creates agent instances from database records.

This is the ONLY way agents should be instantiated.
The factory maintains a mapping between agent names and Python implementation classes.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from config.settings import AGENTFLOW_AGENT_PACKAGES, AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agents.agent import Agent
from framework.agents.discovery import register_agent_package
from framework.agents.sub_agent import SubAgent
from framework.context.tool_context import ensure_request_cache
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import get_current_tenant, get_database
from framework.database.proposed_assignments import assignment_text
from framework.execution_contract import ExecutionType
from framework.extensions import loader
from framework.integrations import availability
from framework.integrations.availability import _required_integration_dependencies_for_tool
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentAccess
from framework.models.approval_models import ApprovalConfig
from framework.observability.tracing import start_span
from framework.security.redaction import exception_log_data
from framework.services.agent_build_snapshot import AgentBuildSnapshot, load_agent_build_snapshot
from framework.services.agent_relationship_authority_service import get_active_sub_agent_relationships
from framework.services.agent_tool_assignment_service import active_tool_authority
from framework.tool_catalog import AGENT_MESSAGE_TOOL_NAME
from framework.tools import assigned_catalog
from framework.tools.tool import Tool
from framework.utils.async_tasks import bounded_gather, cancel_and_drain
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)


class AgentNotFoundError(ValueError):
    """Raised when an agent row is absent from the tenant database."""


class AgentFactory:
    """
    Factory for creating agent instances from database records.

    This factory maintains a mapping between agent names and Python implementation classes.
    It ensures all agents are created with proper database-backed configuration.
    """

    # Mapping of agent name to implementation class
    _implementations: dict[str, type[Agent]] = {}
    _implementation_packages_loaded = False

    @staticmethod
    async def _resolve_assignment_tools(
        agent: Agent, tool_names: list[str], *, snapshot: AgentBuildSnapshot | None = None
    ) -> list[Tool]:
        """Resolve one DB-authoritative assignment snapshot to runtime tools."""

        with start_span("agent.registry.resolve_assigned_tools"):
            tools, available_tools = await assigned_catalog.resolve_assigned_tools(
                agent.name, tool_names, persisted_tools=snapshot.tools if snapshot is not None else None
            )
        agent._unloadable_tool_count = len(set(tool_names) - {tool.name for tool in tools})
        agent._integration_dependent_tools = tuple(
            tool for tool in tools if _required_integration_dependencies_for_tool(tool)
        )
        agent._active_available_tool_names = frozenset(tool.name for tool in available_tools)
        return available_tools

    @classmethod
    def ensure_implementations_registered(cls) -> None:
        """
        Ensure system agent implementations are registered in this process.

        Worker processes do not run API lifespan startup, so they must bootstrap
        agent implementations explicitly before create_from_db().
        """

        # The loader caches completed compositions and preserves failures. Extension
        # callbacks may register individual agents before package discovery runs.
        loader.load_configured_extensions()
        if cls._implementation_packages_loaded:
            return
        for package_name in AGENTFLOW_AGENT_PACKAGES:
            register_agent_package(package_name)
        if not cls._implementations:
            raise RuntimeError("Agent implementation bootstrap completed but no implementations were registered.")
        cls._implementation_packages_loaded = True

    @classmethod
    def register_implementation(cls, agent_name: str, implementation_class: type[Agent]) -> None:
        """
        Register an agent implementation class.

        Args:
            agent_name: The agent name (e.g., 'MainAgent', 'RecordsAgent')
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
        logger.debug(f"Registered agent implementation: {agent_name} -> {implementation_class.__name__}")

    @classmethod
    async def create_from_db(
        cls,
        agent_id: str,
        llm_service: Any = None,
        _loading_path: tuple[str, ...] | None = None,
        _build_cache: dict[str, asyncio.Future[Agent]] | None = None,
        _snapshot: AgentBuildSnapshot | None = None,
    ) -> Agent:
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
            _loading_path: Internal — ancestor chain for cycle detection.
            _build_cache: Internal — shared ``{agent_id: build_task}`` map for
                one build tree so a sub-agent referenced by multiple parents
                is constructed exactly once even though siblings are built
                concurrently (``_load_sub_agents`` gathers them). The first
                caller for an id schedules the build task; any concurrent or
                later caller awaits that same task. Created fresh per
                top-level call; never a cross-request cache.

        Returns:
            Configured agent instance

        Raises:
            AgentNotFoundError: If the agent row is absent from the tenant database
            ValueError: If no implementation is available or the agent graph is invalid
            RuntimeError: If the database is unavailable
        """
        agent_id = str(agent_id)
        loading_path = _loading_path or ()
        if agent_id in loading_path:
            cycle_path = " -> ".join((*loading_path, agent_id))
            raise ValueError(f"Cycle detected while loading sub-agents: {cycle_path}")
        loading_path = (*loading_path, agent_id)

        owns_tree = _build_cache is None
        if _build_cache is None:
            _build_cache = {}

        existing = _build_cache.get(agent_id)
        if existing is not None:
            # Same id already being built (or built) in this tree — await the
            # one shared build instead of constructing a duplicate. Awaiting a
            # done task just returns its result. Shield it so cancellation of
            # one waiter does not cancel the shared build for sibling waiters.
            return await cls._await_shared_build(agent_id, existing, _build_cache)

        build_task = asyncio.ensure_future(
            cls._build_from_db(
                agent_id,
                llm_service=llm_service,
                loading_path=loading_path,
                build_cache=_build_cache,
                snapshot=_snapshot,
            )
        )
        _build_cache[agent_id] = build_task
        try:
            return await cls._await_shared_build(agent_id, build_task, _build_cache)
        except BaseException:
            if owns_tree:
                # A root with no remaining owner must not leave shielded DB or
                # child-build work running after cancellation or a graph error.
                await cancel_and_drain(_build_cache.values())
            raise

    @staticmethod
    async def _await_shared_build(
        agent_id: str,
        build_task: asyncio.Future[Agent],
        build_cache: dict[str, asyncio.Future[Agent]],
    ) -> Agent:
        """Await a per-tree build task without letting caller cancellation cancel it."""
        try:
            return await asyncio.shield(build_task)
        except asyncio.CancelledError:
            if build_task.cancelled() and build_cache.get(agent_id) is build_task:
                del build_cache[agent_id]
            raise
        except BaseException:
            # Drop the slot so a later independent attempt can retry. Other
            # waiters on this task observe the same failure (the task already
            # retrieves its own exception via this await).
            if build_cache.get(agent_id) is build_task:
                del build_cache[agent_id]
            raise

    @classmethod
    async def _build_from_db(
        cls,
        agent_id: str,
        llm_service: Any,
        loading_path: tuple[str, ...],
        build_cache: dict[str, asyncio.Future[Agent]],
        snapshot: AgentBuildSnapshot | None = None,
    ) -> Agent:
        """Construct one agent (and recurse into its sub-agents).

        Cycle detection and the per-tree de-duplication live in
        ``create_from_db``; this method does the actual building.
        """
        db = await get_database()
        if not db:
            raise RuntimeError("Database not configured. Cannot create agent from database.")

        if snapshot is None:
            with start_span("agent.registry.build_snapshot"):
                snapshot = await load_agent_build_snapshot(db, agent_id)
        if agent_id in snapshot.errors:
            raise ValueError(snapshot.errors[agent_id])
        agent_data = snapshot.configs.get(agent_id)
        if not agent_data:
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        if not agent_data.is_system_agent:
            # User-created agent: No Python class, use base SubAgent
            logger.info(f"Creating user-defined agent '{agent_data.name}' without Python class")

            agent = SubAgent(
                config=agent_data,
                llm_service=llm_service,
            )

            # Store database agent_id
            agent._db_agent_id = agent_id
            agent._id = agent_id

            # Initialize the runtime container before authoritative assignment hydration.
            agent._ensure_initialized()
            agent.approval_config = cls.sub_agent_approval_config(agent_data)

            assignments_by_agent_id = snapshot.assignments
            assignments = assignments_by_agent_id.get(agent_id)
            if assignments is None:
                raise AgentNotFoundError(f"Agent {agent_id} is inactive or missing from the assignment catalog")
            cls._apply_tool_authority_snapshot(agent, assignments)
            enabled_tool_assignments = sorted(agent._active_tool_assignment_names)

            if enabled_tool_assignments:
                for tool in await cls._resolve_assignment_tools(agent, enabled_tool_assignments, snapshot=snapshot):
                    agent.register_tool(tool)
                    logger.debug(f"Loaded tool '{tool.name}' for user agent '{agent.name}'")

            await cls._load_tool_catalog_approval_defaults(db, agent, agent_id, snapshot=snapshot)
            await cls._load_tool_config_overrides(db, agent, agent_id, snapshot=snapshot)
            await cls._load_agent_knowledge_bases(db, agent, agent_id, snapshot=snapshot)
            await cls._load_sub_agents(
                db, agent, agent_id, loading_path=loading_path, build_cache=build_cache, snapshot=snapshot
            )

            logger.info(f"Created user agent '{agent.name}' with {len(enabled_tool_assignments)} assigned tools")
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
        if isinstance(agent, SubAgent):
            agent._id = agent_id

        # Initialize the runtime container before authoritative assignment hydration.
        agent._ensure_initialized()
        if isinstance(agent, SubAgent):
            agent.approval_config = cls.sub_agent_approval_config(agent_data)

        assignments_by_agent_id = snapshot.assignments
        assignments = assignments_by_agent_id.get(agent_id)
        if assignments is None:
            raise AgentNotFoundError(f"Agent {agent_id} is inactive or missing from the assignment catalog")
        cls._apply_tool_authority_snapshot(agent, assignments)

        # Resolve directly from the DB snapshot captured above. TenantToolState
        # remains an optional catalog accelerator, never construction authority.
        effective_tools = await cls._resolve_assignment_tools(
            agent, sorted(agent._active_tool_assignment_names), snapshot=snapshot
        )
        agent._register_tools(effective_tools)

        await cls._load_tool_catalog_approval_defaults(db, agent, agent_id, snapshot=snapshot)
        await cls._load_tool_config_overrides(db, agent, agent_id, snapshot=snapshot)

        await cls._load_agent_knowledge_bases(db, agent, agent_id, snapshot=snapshot)
        await cls._load_sub_agents(
            db, agent, agent_id, loading_path=loading_path, build_cache=build_cache, snapshot=snapshot
        )

        logger.info(f"Created agent '{agent.name}' (ID: {agent_id}) from database")
        return agent

    @staticmethod
    def _apply_tool_authority_snapshot(agent: Agent, assignments: Any) -> None:
        """Pin the assignment and agent-version snapshot used by cache validation and dispatch."""
        agent._active_tool_assignment_names, agent._active_tool_policy_fingerprints = active_tool_authority(assignments)
        agent._active_agent_updated_at = assignments.agent_updated_at

    @classmethod
    async def _load_tool_catalog_approval_defaults(
        cls, db: Any, agent: Agent, agent_id: str, *, snapshot: AgentBuildSnapshot | None = None
    ) -> None:
        """Load tenant-global catalog approval defaults below per-agent overrides."""
        tool_names = list(getattr(agent.tool_manager, "tools", {}).keys())
        if not tool_names:
            return

        if snapshot is not None:
            rows = [row for row in snapshot.catalog_policies[agent_id] if row.name in tool_names]
        else:
            rows = await cls._read_tool_catalog_policies(db, agent_id, tool_names)
        cls._apply_tool_catalog_policies(agent, agent_id, rows)

    @staticmethod
    async def _read_tool_catalog_policies(
        db: Any, agent_id: str, tool_names: list[str], *, session: AsyncSession | None = None
    ):
        try:
            async with session_scope(db, session) as scoped:
                result = await scoped.execute(
                    assignment_text("""
                        SELECT t.name, t.configuration
                        FROM tools t
                        JOIN agent_tools at ON at.tool_id = t.id
                        WHERE at.agent_id = :agent_id
                          AND at.archived_at IS NULL
                          AND (t.available = true AND t.archived_at IS NULL)
                          AND t.name = ANY(:tool_names)
                    """),
                    {"agent_id": agent_id, "tool_names": tool_names},
                )
                rows = result.fetchall()
        except Exception as e:  # noqa: BLE001 — policy hydration must fail closed on infrastructure errors.
            logger.error(
                "Failed to load tool catalog approval defaults",
                event="agent_factory.tool_catalog_policies.load_failed",
                data={"agent_id": agent_id, **exception_log_data(e)},
            )
            raise RuntimeError(f"Could not hydrate tool catalog approval policy for agent '{agent_id}'") from e

        return rows

    @staticmethod
    def _apply_tool_catalog_policies(agent: Agent, agent_id: str, rows) -> None:
        agent.tool_manager.apply_catalog_policies(agent_id, rows)

    @classmethod
    async def _load_tool_config_overrides(
        cls, db: Any, agent: Agent, agent_id: str, *, snapshot: AgentBuildSnapshot | None = None
    ) -> None:
        """Load per-agent tool execution overrides from agent_tools.config."""
        try:
            tool_configs = (
                snapshot.assignment_policies[agent_id]
                if snapshot is not None
                else await AgentAssignmentStore(db).get_agent_tool_configs(agent_id)
            )
        except Exception as e:  # noqa: BLE001 — policy hydration must fail closed on infrastructure errors.
            logger.error(
                "Failed to load tool configs",
                event="agent_factory.tool_configs.load_failed",
                data={"agent_id": agent_id, **exception_log_data(e)},
            )
            raise RuntimeError(f"Could not hydrate assigned tool policy for agent '{agent_id}'") from e

        agent.tool_manager.apply_assignment_policies(agent_id, tool_configs)

    @classmethod
    def sub_agent_approval_config(cls, agent_data: Any) -> ApprovalConfig | None:
        """Resolve the delegation approval config the runtime enforces for a sub-agent.

        Dispatch reads the sub-agent instance's ``approval_config`` through
        ``ToolManager.get_effective_approval_config`` (sub-agents have no tool
        catalog row, so no per-agent override can shadow it). This method puts
        that value on the instance at build time and answers the same question
        for the sub-agent API, so the panel and dispatch cannot disagree.

        ``agents.extra_metadata.require_approval`` is the tenant setting and
        wins whenever it is present — for a code-defined sub-agent too, where
        ``@sub_agent(require_approval=...)`` supplies only the default (and its
        timeout/escalation terms, which a tenant "on" keeps).
        """
        metadata = {} if agent_data.metadata is None else agent_data.metadata
        if not isinstance(metadata, dict):
            raise ValueError("agents.metadata must be an object or null")

        default_config: ApprovalConfig | None = None
        if agent_data.is_system_agent:
            cls.ensure_implementations_registered()
            implementation = cls._implementations.get(agent_data.name)
            if implementation is not None and issubclass(implementation, SubAgent):
                default_config = implementation._sub_agent_definition.approval_config

        if "require_approval" not in metadata:
            return default_config
        require_approval = metadata["require_approval"]
        if not isinstance(require_approval, bool):
            raise ValueError("agents.metadata.require_approval must be a boolean")
        if not require_approval:
            return None
        if default_config is not None:
            return default_config.model_copy(update={"enabled": True})
        return ApprovalConfig(enabled=True)

    @classmethod
    async def _load_agent_knowledge_bases(
        cls, db: Any, agent: Agent, agent_id: str, *, snapshot: AgentBuildSnapshot | None = None
    ) -> None:
        """Load knowledge base associations from the agent_knowledge_bases junction table."""
        kb_ids = (
            snapshot.knowledge_bases[agent_id]
            if snapshot is not None
            else await AgentAssignmentStore(db).get_knowledge_bases(agent_id)
        )
        agent._registered_knowledge_bases = kb_ids
        logger.debug(f"Loaded {len(kb_ids)} knowledge bases for agent '{agent.name}'")

    @classmethod
    async def _load_sub_agents(
        cls,
        db: Any,
        parent_agent: Agent,
        parent_id: str,
        loading_path: tuple[str, ...] | None = None,
        build_cache: dict[str, asyncio.Future[Agent]] | None = None,
        snapshot: AgentBuildSnapshot | None = None,
    ) -> None:
        """
        Load sub-agent relationships from database and register them as tools.

        Sub-agents must be registered as TOOLS with the parent agent
        so the LLM can call them. Simply storing IDs is not enough.

        ``build_cache`` is the per-tree future map threaded straight through
        to ``create_from_db``; that method owns the "build a shared
        sub-agent exactly once" guarantee, so this method only skips
        children already attached to *this* parent.
        """
        try:
            child_rows = (
                snapshot.relationships[parent_id]
                if snapshot is not None
                else (await get_active_sub_agent_relationships(db, [parent_id])).get(parent_id, ())
            )
            parent_agent._active_sub_agent_fingerprints = {
                relationship.child_id: relationship.fingerprint for relationship in child_rows
            }

            if not child_rows:
                return

            available_child_rows = await cls._filter_available_sub_agents(
                parent_agent,
                [(relationship.child_id, relationship.child_name) for relationship in child_rows],
            )
            child_ids = [child_id for child_id, _child_name in available_child_rows]
            parent_agent._active_available_sub_agent_ids = frozenset(child_ids)
            if not child_ids:
                return

            path = loading_path or (parent_id,)
            cyclic_child_ids = [child_id for child_id in child_ids if child_id in path]
            if cyclic_child_ids:
                cycle_path = " -> ".join((*path, cyclic_child_ids[0]))
                raise ValueError(f"Cycle detected while loading sub-agents: {cycle_path}")

            logger.info(f"Loading {len(child_ids)} sub-agents for '{parent_agent.name}'")

            to_load: list[str] = []
            loaded_by_child_id: dict[str, Agent] = {}
            for child_id in child_ids:
                parent_agent.register_sub_agent_id(child_id)

                cached_sub_agent = parent_agent._sub_agents_cache.get(child_id)
                registered = parent_agent.tool_manager.get_tool_by_id(child_id)
                if isinstance(registered, SubAgent) and registered.role == ExecutionType.SUB_AGENT:
                    cached_sub_agent = registered

                if cached_sub_agent is not None:
                    loaded_by_child_id[child_id] = cached_sub_agent
                    parent_agent._sub_agents_cache[child_id] = cached_sub_agent
                    continue

                to_load.append(child_id)

            results = await bounded_gather(
                *(
                    cls.create_from_db(
                        cid,
                        llm_service=parent_agent._llm_service,
                        _loading_path=path,
                        _build_cache=build_cache,
                        _snapshot=snapshot,
                    )
                    for cid in to_load
                ),
            )
            for child_id, sub_agent in zip(to_load, results, strict=True):
                loaded_by_child_id[child_id] = sub_agent

            for child_id in child_ids:
                sub_agent = loaded_by_child_id[child_id]
                sub_agent = cls._parent_scoped_sub_agent(parent_agent, sub_agent)
                if not parent_agent.tool_manager.has_tool_id(child_id):
                    if not isinstance(sub_agent, SubAgent):
                        raise TypeError(f"Agent '{sub_agent.name}' is not a sub-agent")
                    parent_agent.register_sub_agent(sub_agent)
                parent_agent._sub_agents_cache[child_id] = sub_agent
                logger.debug(f"Registered sub-agent '{sub_agent.name}' as tool for '{parent_agent.name}'")

        except Exception as e:
            e.add_note(f"Could not load sub-agents for agent {parent_id}")
            raise

    @classmethod
    async def _filter_available_sub_agents(
        cls,
        parent_agent: Agent,
        child_rows: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
            return child_rows

        tenant_id = get_current_tenant()
        ensure_request_cache()
        availability_checks = await bounded_gather(
            *(
                availability.agent_available_for_integrations(
                    child_name,
                    parent_agent_name=parent_agent.name,
                    tenant_id=tenant_id,
                )
                for _child_id, child_name in child_rows
            )
        )
        available_rows: list[tuple[str, str]] = []
        for (child_id, child_name), is_available in zip(child_rows, availability_checks, strict=True):
            if is_available:
                available_rows.append((child_id, child_name))
                continue
            logger.info(
                f"Skipping sub-agent '{child_name}' for '{parent_agent.name}' because a required integration "
                "is not configured"
            )
        return available_rows

    @classmethod
    def _parent_scoped_sub_agent(cls, parent_agent: Agent, sub_agent: Agent) -> Agent:
        """Return a parent-scoped sub-agent instance when it inherits parent tools.

        Most sub-agents are safe to share within one build tree. A default
        worker that exposes the dispatching parent's tool scope is not: the
        instance under ``ResearchAgent`` must not carry ``MainAgent``'s tools.
        For those marked classes, build a runtime sibling with the same DB identity:
        inherit plain tools while retaining its own coordination policies and children.
        """
        if not getattr(type(sub_agent), "_inherit_parent_tools", False):
            return sub_agent

        parent_id = parent_agent._db_agent_id or parent_agent.config.id or parent_agent.name
        if getattr(sub_agent, "parent_agent_id", None) == parent_id:
            return sub_agent
        if not isinstance(sub_agent, SubAgent):
            raise RuntimeError(f"Agent '{sub_agent.name}' inherits parent tools but is not a sub-agent")

        scoped = type(sub_agent)(
            config=sub_agent.config,
            llm_service=parent_agent._llm_service,
            parent_agent_id=parent_id,
        )
        scoped._db_agent_id = sub_agent._db_agent_id
        scoped._tool_assignment_agent_id = parent_id
        scoped._tool_assignment_policy_fingerprints = parent_agent._active_tool_policy_fingerprints
        scoped._active_tool_assignment_names = sub_agent._active_tool_assignment_names
        scoped._active_tool_policy_fingerprints = sub_agent._active_tool_policy_fingerprints
        scoped._active_agent_updated_at = sub_agent._active_agent_updated_at
        scoped._active_sub_agent_fingerprints = sub_agent._active_sub_agent_fingerprints
        scoped._active_available_tool_names = sub_agent._active_available_tool_names
        scoped._integration_dependent_tools = sub_agent._integration_dependent_tools
        scoped._active_available_sub_agent_ids = sub_agent._active_available_sub_agent_ids
        scoped._id = sub_agent.id
        scoped._registered_knowledge_bases = list(sub_agent._registered_knowledge_bases)
        scoped._ensure_initialized()
        scoped._sub_agent_ids = list(sub_agent._sub_agent_ids)
        for child in sub_agent.sub_agents.values():
            if child.name not in scoped.sub_agents:
                scoped.register_sub_agent(child)
        cls._copy_parent_plain_tools(parent_agent, scoped)
        cls._register_own_execution_tools(sub_agent, scoped)
        return scoped

    @staticmethod
    def _owns_execution_tool(tool: Tool) -> bool:
        """Keep coordination bound to the executing agent when other tools are inherited."""
        return (
            tool.name == AGENT_MESSAGE_TOOL_NAME
            or getattr(tool, "requires_sub_agents", False)
            or getattr(tool, "requires_background_run", False)
        )

    @classmethod
    def _register_own_execution_tools(cls, sub_agent: Agent, scoped: Agent) -> None:
        """Keep the worker's own coordination grants and policies instead of the parent's."""
        own_names: set[str] = set()
        for tool in sub_agent.tool_manager.get_filtered_tools(format="objects"):
            if tool.role != ExecutionType.TOOL or not cls._owns_execution_tool(tool):
                continue
            cls._copy_tool_registration(sub_agent, scoped, tool)
            own_names.add(tool.name)
        scoped._own_assignment_tool_names = frozenset(own_names)

    @classmethod
    def _copy_parent_plain_tools(cls, parent_agent: Agent, sub_agent: Agent) -> None:
        for tool in parent_agent.tool_manager.get_filtered_tools(format="objects"):
            if tool.role != ExecutionType.TOOL:
                continue
            if cls._owns_execution_tool(tool):
                continue
            if sub_agent.tool_manager.has_tool_id(tool.id):
                continue
            if tool.name in sub_agent.tool_manager.tools:
                logger.warning(
                    f"Skipping inherited tool '{tool.name}' for '{sub_agent.name}': name already registered",
                    event="agent_factory.inherited_tool.duplicate_skipped",
                )
                continue

            cls._copy_tool_registration(parent_agent, sub_agent, tool)

    @staticmethod
    def _copy_tool_registration(source: Agent, target: Agent, tool: Tool) -> None:
        target.register_tool(tool)
        if source.tool_manager.has_approval_override(tool.name):
            target.tool_manager.set_approval_override(tool.name, source.tool_manager.get_approval_override(tool.name))
        if source.tool_manager.has_execution_timeout_override(tool.name):
            target.tool_manager.set_execution_timeout_override(
                tool.name, source.tool_manager.get_execution_timeout_override(tool.name)
            )
        target.tool_manager.set_locked_arguments(tool.name, source.tool_manager.get_locked_arguments(tool.name))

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
    def is_sub_agent(cls, agent_name: str) -> bool:
        """Return whether the registered code implementation is a sub-agent."""
        cls.ensure_implementations_registered()
        implementation = cls._implementations.get(agent_name)
        return implementation is not None and issubclass(implementation, SubAgent)

    @classmethod
    def inherits_parent_tools(cls, agent_name: str) -> bool:
        """Return whether the agent's implementation class inherits its parent's tools.

        Agents flagged this way (e.g. ``DefaultSubAgent``) expose the
        dispatching parent's plain-tool scope; of their own assignments they
        keep only the background-only tools — so they are unusable as a
        conversation root. Only code-based system agents
        can set the flag; user-created sub-agents have no implementation class
        and always return ``False``.
        """
        cls.ensure_implementations_registered()
        impl_class = cls._implementations.get(agent_name)
        return bool(getattr(impl_class, "_inherit_parent_tools", False))

    @classmethod
    def agent_access(cls, agent_name: str) -> AgentAccess:
        """Read access restrictions from code, never mutable tenant metadata; database-only agents are open."""
        cls.ensure_implementations_registered()
        implementation = cls._implementations.get(agent_name)
        return "everyone" if implementation is None else implementation._agent_definition.access

    @classmethod
    def clear_registrations_for_testing(cls) -> None:
        """
        Clear all registered implementations.

        Useful for testing.
        """
        cls._implementations.clear()
        cls._implementation_packages_loaded = False
        logger.debug("Cleared all agent implementations")
