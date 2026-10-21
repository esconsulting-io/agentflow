"""
Agent Factory - Creates agent instances from database records.

This is the ONLY way agents should be instantiated.
The factory maintains a mapping between agent names and Python implementation classes.
"""

import asyncio
import logging
from typing import Any

from sqlalchemy import text

from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agents.agent import Agent
from framework.context.tool_context import ensure_request_cache
from framework.database.connection import get_current_tenant, get_database
from framework.models.approval_models import validate_approval_timeout_seconds
from framework.models.enums import ExecutionType
from framework.registry import tool_registry
from framework.services.agent_build_snapshot import AgentBuildSnapshot, load_agent_build_snapshot
from framework.services.agent_relationship_authority_service import get_active_sub_agent_relationships
from framework.services.agent_tool_assignment_service import active_tool_authority
from framework.tools.tool import Tool

logger = logging.getLogger(__name__)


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

    @staticmethod
    async def _resolve_assignment_tools(
        agent: Agent, tool_names: list[str], *, snapshot: AgentBuildSnapshot | None = None
    ) -> list[Tool]:
        """Resolve one DB-authoritative assignment snapshot to runtime tools."""
        from framework.integrations.availability import (
            _required_integration_dependencies_for_tool,
            filter_required_integration_tools,
        )
        from framework.services.tool_service import ToolService, tool_runtime_from_data

        registered_tools = {name: tool_registry.get_tool(name) for name in tool_names}
        missing_names = [name for name in tool_names if registered_tools[name] is None]
        persisted_tools = (
            snapshot.tools
            if snapshot is not None
            else {tool.name: tool for tool in await ToolService.list_tools_by_names(missing_names)}
        )
        tools = []
        for tool_name in tool_names:
            tool = registered_tools[tool_name]
            if tool is None:
                persisted_tool = persisted_tools.get(tool_name)
                tool = tool_runtime_from_data(persisted_tool) if persisted_tool is not None else None
            if tool is None:
                raise ValueError(
                    f"Active assignment for tool '{tool_name}' on agent '{agent.name}' has no catalog tool"
                )
            tools.append(tool)
        agent._integration_dependent_tools = tuple(
            tool for tool in tools if _required_integration_dependencies_for_tool(tool)
        )
        available_tools = await filter_required_integration_tools(tools, tenant_id=get_current_tenant())
        agent._active_available_tool_names = frozenset(tool.name for tool in available_tools)
        return available_tools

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
            raise RuntimeError("Failed to import agent implementations bootstrap module 'agents'.") from exc

        register_agent_implementations()
        from framework.extensions import load_configured_extensions

        load_configured_extensions()
        if not cls._implementations:
            raise RuntimeError("Agent implementation bootstrap completed but no implementations were registered.")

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
        _build_cache: dict[str, "asyncio.Future[Agent]"] | None = None,
        _snapshot: AgentBuildSnapshot | None = None,
        *,
        admit_catalog: bool = False,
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
            admit_catalog: Read catalog readiness on the snapshot lease and raise
                ``TenantCatalogNotReady`` when it is unready. Only the registry
                entry path passes it; every other caller builds without the gate.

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
                admit_catalog=admit_catalog,
            )
        )
        _build_cache[agent_id] = build_task
        try:
            return await cls._await_shared_build(agent_id, build_task, _build_cache)
        except BaseException:
            if owns_tree:
                # A root with no remaining owner must not leave shielded DB or
                # child-build work running after cancellation or a graph error.
                tasks = list(_build_cache.values())
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            raise

    @staticmethod
    async def _await_shared_build(
        agent_id: str,
        build_task: "asyncio.Future[Agent]",
        build_cache: dict[str, "asyncio.Future[Agent]"],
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
        build_cache: dict[str, "asyncio.Future[Agent]"],
        snapshot: AgentBuildSnapshot | None = None,
        admit_catalog: bool = False,
    ) -> Agent:
        """Construct one agent (and recurse into its sub-agents).

        Cycle detection and the per-tree de-duplication live in
        ``create_from_db``; this method does the actual building.
        """
        db = await get_database()
        if not db:
            raise RuntimeError("Database not configured. Cannot create agent from database.")

        if snapshot is None:
            snapshot = await load_agent_build_snapshot(db, agent_id, admit=admit_catalog)
        if agent_id in snapshot.errors:
            raise ValueError(snapshot.errors[agent_id])
        agent_data = snapshot.configs.get(agent_id)
        if not agent_data:
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        if not agent_data.is_system_agent:
            # User-created agent: No Python class, use base SubAgent
            from framework.agents.sub_agent import SubAgent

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
            cls._apply_metadata_approval_config(agent_data, agent)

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
        if hasattr(agent, "_id"):
            agent._id = agent_id

        # Initialize the runtime container before authoritative assignment hydration.
        agent._ensure_initialized()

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
    async def _read_tool_catalog_policies(db: Any, agent_id: str, tool_names: list[str]):
        try:
            async with db.async_session_factory() as session:
                result = await session.execute(
                    text("""
                        SELECT t.name, t.configuration
                        FROM tools t
                        JOIN agent_tools at ON at.tool_id = t.id
                        WHERE at.agent_id = :agent_id
                          AND at.is_active = true
                          AND t.is_active = true
                          AND t.name = ANY(:tool_names)
                    """),
                    {"agent_id": agent_id, "tool_names": tool_names},
                )
                rows = result.fetchall()
        except Exception as e:  # noqa: BLE001 — policy hydration must fail closed on infrastructure errors.
            logger.error(f"Failed to load tool catalog approval defaults for agent {agent_id}: {e}")
            raise RuntimeError(f"Could not hydrate tool catalog approval policy for agent '{agent_id}'") from e

        return rows

    @staticmethod
    def _apply_tool_catalog_policies(agent: Agent, agent_id: str, rows) -> None:
        from framework.models.approval_models import ApprovalConfig

        for row in rows:
            tool_name = str(row.name)
            try:
                cfg = {} if row.configuration is None else row.configuration
                if not isinstance(cfg, dict):
                    raise ValueError("tool catalog configuration must be an object")
                if "require_approval" not in cfg:
                    continue
                require_approval = cfg["require_approval"]
                if not isinstance(require_approval, bool):
                    raise ValueError("require_approval must be a boolean")
                if require_approval:
                    timeout = validate_approval_timeout_seconds(cfg.get("approval_timeout"))
                    agent.tool_manager.set_approval_override(
                        tool_name, ApprovalConfig(enabled=True, timeout_seconds=timeout)
                    )
                else:
                    agent.tool_manager.set_approval_override(tool_name, None)
            except Exception as e:  # noqa: BLE001 — invalid policy data must fail closed per tool.
                agent.tool_manager.remove_tool(tool_name)
                logger.error(
                    f"Disabled tool '{tool_name}' for agent {agent_id} because its catalog config is invalid: {e}"
                )

    @classmethod
    async def _load_tool_config_overrides(
        cls, db: Any, agent: Agent, agent_id: str, *, snapshot: AgentBuildSnapshot | None = None
    ) -> None:
        """Load per-agent tool execution overrides from agent_tools.config."""
        from framework.models.approval_models import ApprovalConfig

        try:
            tool_configs = (
                snapshot.assignment_policies[agent_id]
                if snapshot is not None
                else await db.get_agent_tool_configs(agent_id)
            )
        except Exception as e:  # noqa: BLE001 — policy hydration must fail closed on infrastructure errors.
            logger.error(f"Failed to load tool configs for agent {agent_id}: {e}")
            raise RuntimeError(f"Could not hydrate assigned tool policy for agent '{agent_id}'") from e

        for tool_name, cfg in tool_configs.items():
            try:
                if not isinstance(cfg, dict):
                    raise ValueError("tool config must be an object")
                if "require_approval" in cfg:
                    require_approval = cfg["require_approval"]
                    if not isinstance(require_approval, bool):
                        raise ValueError("require_approval must be a boolean")
                    if require_approval:
                        timeout = validate_approval_timeout_seconds(cfg.get("approval_timeout"))
                        agent.tool_manager.set_approval_override(
                            tool_name, ApprovalConfig(enabled=True, timeout_seconds=timeout)
                        )
                    else:
                        agent.tool_manager.set_approval_override(tool_name, None)
                if "execution_timeout" in cfg:
                    timeout = cfg["execution_timeout"]
                    if timeout is None:
                        agent.tool_manager.clear_execution_timeout_override(tool_name)
                    elif isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
                        raise ValueError("execution_timeout must be a positive number")
                    else:
                        agent.tool_manager.set_execution_timeout_override(tool_name, float(timeout))
            except Exception as e:  # noqa: BLE001 — invalid policy data must fail closed per tool
                agent.tool_manager.remove_tool(tool_name)
                logger.error(
                    f"Disabled tool '{tool_name}' for agent {agent_id} because its assignment config is invalid: {e}"
                )

    @staticmethod
    def metadata_requires_approval(agent_data: Any) -> bool | None:
        metadata = {} if agent_data.metadata is None else agent_data.metadata
        if not isinstance(metadata, dict):
            raise ValueError("agents.metadata must be an object or null")
        if "require_approval" not in metadata:
            return None
        require_approval = metadata["require_approval"]
        if not isinstance(require_approval, bool):
            raise ValueError("agents.metadata.require_approval must be a boolean")
        return require_approval

    @staticmethod
    def _apply_metadata_approval_config(agent_data: Any, agent: Agent) -> None:
        require_approval = AgentFactory.metadata_requires_approval(agent_data)
        if require_approval is None:
            return
        if not require_approval:
            agent.approval_config = None
            return

        from framework.models.approval_models import ApprovalConfig

        agent.approval_config = ApprovalConfig(enabled=True)

    @classmethod
    async def _load_agent_knowledge_bases(
        cls, db: Any, agent: Agent, agent_id: str, *, snapshot: AgentBuildSnapshot | None = None
    ) -> None:
        """Load knowledge base associations from the agent_knowledge_bases junction table."""
        kb_ids = snapshot.knowledge_bases[agent_id] if snapshot is not None else await db.get_knowledge_bases(agent_id)
        agent._registered_knowledge_bases = kb_ids
        logger.debug(f"Loaded {len(kb_ids)} knowledge bases for agent '{agent.name}'")

    @classmethod
    async def _load_sub_agents(
        cls,
        db: Any,
        parent_agent: Agent,
        parent_id: str,
        loading_path: tuple[str, ...] | None = None,
        build_cache: dict[str, "asyncio.Future[Agent]"] | None = None,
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
                if registered and registered.role == ExecutionType.SUB_AGENT:
                    cached_sub_agent = registered

                if cached_sub_agent is not None:
                    loaded_by_child_id[child_id] = cached_sub_agent
                    parent_agent._sub_agents_cache[child_id] = cached_sub_agent
                    continue

                to_load.append(child_id)

            results = await asyncio.gather(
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
                    parent_agent.register_sub_agent(sub_agent)
                parent_agent._sub_agents_cache[child_id] = sub_agent
                logger.debug(f"Registered sub-agent '{sub_agent.name}' as tool for '{parent_agent.name}'")

        except Exception as e:
            logger.error(f"Could not load sub-agents for agent {parent_id}: {e}")
            raise

    @classmethod
    async def _filter_available_sub_agents(
        cls,
        parent_agent: Agent,
        child_rows: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
            return child_rows

        from framework.integrations.availability import agent_available_for_integrations

        tenant_id = get_current_tenant()
        ensure_request_cache()
        availability_checks = await asyncio.gather(
            *(
                agent_available_for_integrations(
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
        For those marked classes, build a shallow runtime sibling with the same
        DB identity and copy only plain-tool entries from the parent.
        """
        if not getattr(type(sub_agent), "_inherit_parent_tools", False):
            return sub_agent

        parent_id = parent_agent._db_agent_id or parent_agent.config.id or parent_agent.name
        if getattr(sub_agent, "parent_agent_id", None) == parent_id:
            return sub_agent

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
        cls._copy_parent_plain_tools(parent_agent, scoped)
        return scoped

    @staticmethod
    def _copy_parent_plain_tools(parent_agent: Agent, sub_agent: Agent) -> None:
        for tool in parent_agent.tool_manager.get_filtered_tools(format="objects"):
            if tool.role != ExecutionType.TOOL:
                continue
            if sub_agent.tool_manager.has_tool_id(tool.id):
                continue
            if tool.name in sub_agent.tool_manager.tools:
                logger.warning(f"Skipping inherited tool '{tool.name}' for '{sub_agent.name}': name already registered")
                continue

            sub_agent.register_tool(tool)
            if parent_agent.tool_manager.has_approval_override(tool.name):
                sub_agent.tool_manager.set_approval_override(
                    tool.name,
                    parent_agent.tool_manager.get_approval_override(tool.name),
                )
            if parent_agent.tool_manager.has_execution_timeout_override(tool.name):
                sub_agent.tool_manager.set_execution_timeout_override(
                    tool.name,
                    parent_agent.tool_manager.get_execution_timeout_override(tool.name),
                )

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
    def inherits_parent_tools(cls, agent_name: str) -> bool:
        """Return whether the agent's implementation class inherits its parent's tools.

        Agents flagged this way (e.g. ``DefaultSubAgent``) carry no tools of
        their own — they expose the dispatching parent's plain-tool scope — so
        they are unusable as a conversation root. Only code-based system agents
        can set the flag; user-created sub-agents have no implementation class
        and always return ``False``.
        """
        cls.ensure_implementations_registered()
        impl_class = cls._implementations.get(agent_name)
        return bool(getattr(impl_class, "_inherit_parent_tools", False))

    @classmethod
    def is_admin_only(cls, agent_name: str) -> bool:
        """Read access restrictions from code, never mutable tenant metadata."""
        cls.ensure_implementations_registered()
        return getattr(cls._implementations.get(agent_name), "_admin_only", False) is True

    @classmethod
    def clear_registrations(cls) -> None:
        """
        Clear all registered implementations.

        Useful for testing.
        """
        cls._implementations.clear()
        logger.debug("Cleared all agent implementations")
