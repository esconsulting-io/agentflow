"""
Framework Registry

This module provides centralized registration for tools.
It maintains shared instances to prevent duplication and provides capability control.

Tool state is split into two layers:
1. GlobalToolRegistry — holds code-based tool instances (from @tool decorators).
   These are identical across all tenants.
2. TenantToolState — holds per-tenant tool-agent assignments and user-created tools.
   Loaded lazily from the tenant's database on first access.

Decorators (@tool) are the source of truth for system tool definitions and
initial assignment defaults. On first tenant access, TenantToolState syncs
tool metadata and seed-owned defaults to the DB without a separate seeding
implementation. Persisted ``agent_tools`` rows are the runtime assignment
authority; user-owned rows are never rewritten by later convergence.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Mapping
import threading
from typing import AbstractSet, Any

from sqlalchemy.exc import SQLAlchemyError

from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from framework.tools.integration_dependencies import integration_dependencies_to_dicts
from framework.tools.tool import TOOL_RUNTIME_VISIBILITY_ALWAYS, TOOL_RUNTIME_VISIBILITY_VALUES, Tool

logger = get_logger()

ToolRegistrationHook = Callable[[Tool], None]

# The proposed configuration for a system-tool convergence: the decorator config
# merged with the two operator-owned approval overrides preserved from the DB row.
# Shared by the SET clause and the change-detection guard so a no-op convergence
# leaves ``updated_at`` untouched (unconditional bumps busted every cached
# agent-tree fingerprint on every startup).
_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL = """
    EXCLUDED.configuration
        || CASE
            WHEN tools.configuration ? 'require_approval'
            THEN jsonb_build_object('require_approval', tools.configuration->'require_approval')
            ELSE '{}'::jsonb
        END
        || CASE
            WHEN tools.configuration ? 'approval_timeout'
            THEN jsonb_build_object('approval_timeout', tools.configuration->'approval_timeout')
            ELSE '{}'::jsonb
        END
"""
_SYSTEM_TOOL_IS_ACTIVE_SQL = """
    CASE
        WHEN :runtime_visible_tool THEN true
        WHEN tools.configuration->>'disabled_reason' = 'removed_from_code' THEN true
        ELSE tools.is_active
    END
"""
_SYSTEM_TOOL_UPSERT_SQL = f"""
    INSERT INTO tools (id, name, description, configuration, is_system_tool, is_active)
    VALUES (gen_random_uuid(), :name, :description, CAST(:config AS jsonb), true, true)
    ON CONFLICT (name) DO UPDATE SET
        description = EXCLUDED.description,
        configuration = {_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL},
        is_active = {_SYSTEM_TOOL_IS_ACTIVE_SQL},
        updated_at = CURRENT_TIMESTAMP
    WHERE tools.is_system_tool = true
      AND (
        tools.description IS DISTINCT FROM EXCLUDED.description
        OR tools.configuration IS DISTINCT FROM ({_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL})
        OR tools.is_active IS DISTINCT FROM ({_SYSTEM_TOOL_IS_ACTIVE_SQL})
      )
"""


def _tool_runtime_visibility(tool: Tool) -> str:
    visibility = getattr(tool, "runtime_visibility", TOOL_RUNTIME_VISIBILITY_ALWAYS)
    if not isinstance(visibility, str) or visibility not in TOOL_RUNTIME_VISIBILITY_VALUES:
        return TOOL_RUNTIME_VISIBILITY_ALWAYS
    return visibility


def _tool_implementation_key(tool: Tool) -> tuple[str, str] | None:
    """Return a stable implementation key for duplicate-registration checks."""
    func = getattr(tool, "func", None)
    if func is not None:
        return ("func", f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', '')}")
    function_code = getattr(tool, "function_code", None)
    if isinstance(function_code, str) and function_code.strip():
        return ("code", function_code.strip())
    return None


_TOOL_AGENT_ROLE_VALUES = frozenset({ExecutionType.AGENT.value, ExecutionType.SUB_AGENT.value})


def validate_tool_agent_roles(agent_roles: str | list[str] | None) -> set[str]:
    """Validate decorator-declared role targets for a tool."""
    if agent_roles is None:
        return set()
    if isinstance(agent_roles, str):
        raw_roles = [agent_roles]
    elif isinstance(agent_roles, list):
        raw_roles = agent_roles
    else:
        raise ValueError("agent_role must be str | list[str] | None")
    if not raw_roles:
        raise ValueError("agent_role=[] is ambiguous; omit agent_role to target all roles")

    validated: set[str] = set()
    for index, raw_role in enumerate(raw_roles):
        if not isinstance(raw_role, str):
            raise ValueError(f"agent_role at index {index} must be a string")
        if raw_role not in _TOOL_AGENT_ROLE_VALUES:
            raise ValueError(f"unknown agent_role {raw_role!r}; expected one of: {sorted(_TOOL_AGENT_ROLE_VALUES)}")
        if raw_role in validated:
            raise ValueError(f"duplicate agent_role {raw_role!r}")
        validated.add(raw_role)
    return validated


def validate_runtime_tool_agent_role(agent_role: ExecutionType | str | None) -> str | None:
    """Validate the runtime agent role used for tool lookup."""
    if agent_role is None:
        return None
    value = agent_role.value if isinstance(agent_role, ExecutionType) else agent_role
    if not isinstance(value, str):
        raise ValueError(f"agent_role must be str | ExecutionType | None; got {type(agent_role).__name__}")
    if value not in _TOOL_AGENT_ROLE_VALUES:
        raise ValueError(f"unknown agent_role {value!r}; expected one of: {sorted(_TOOL_AGENT_ROLE_VALUES)}")
    return value


def _tool_targets_agent(
    *,
    agent_name: str,
    agent_role: ExecutionType | str | None = None,
    target_agents: AbstractSet[str] | None = None,
    target_roles: AbstractSet[str] | None = None,
) -> bool:
    names = target_agents or set()
    roles = target_roles or set()
    if not names and not roles:
        return True
    if agent_name in names:
        return True
    return validate_runtime_tool_agent_role(agent_role) in roles


class TenantToolState:
    """
    Per-tenant tool-agent assignments and user-created tools.

    Lazily loaded from the tenant's database on first access. Holds:
    - tenant_active_assignments: active tenant DB assignment rows
    - user_tools: user-created tools stored in the tenant's DB
    """

    def __init__(self):
        self._tenant_active_assignments: dict[str, set[str]] = defaultdict(set)  # tool_name -> {agent_names}
        self._user_tools: dict[str, Tool] = {}  # tool_name -> Tool
        self._loaded: bool = False
        # ``sync_decorator_targets_to_db`` refreshes assignments as part of its
        # convergence contract. Keep that result so startup bootstrap does not
        # immediately repeat the same full sync when lazy state loading begins.
        self._decorator_sync_complete: bool = False
        self._load_lock = asyncio.Lock()

    async def _load_tool_assignments_from_db(self, db: Any) -> int:
        """Load tool-agent assignments from the tenant DB into memory.

        Inactive rows are intentionally absent: runtime needs only the active
        assignment set, while admin APIs read the full table directly.
        """
        assignments_by_agent_id = await get_active_agent_tool_assignments(db)

        self._tenant_active_assignments.clear()
        assignment_count = 0
        for assignments in assignments_by_agent_id.values():
            for tool_name in assignments.tool_names:
                self._tenant_active_assignments[tool_name].add(assignments.agent_name)
                assignment_count += 1

        return assignment_count

    async def ensure_loaded(self) -> None:
        """Load tool-agent assignments and user-created tools from the current tenant's DB."""
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return

            from framework.database.connection import get_database

            db = await get_database()
            if not db or not hasattr(db, "async_session_factory") or db.async_session_factory is None:
                logger.warning("Database not available for loading tenant tool state")
                return

            if not self._decorator_sync_complete:
                await self.sync_decorator_targets_to_db(db, raise_on_error=True)
            try:
                assignment_count = self.active_tool_assignment_count()
                logger.debug(f"Loaded {assignment_count} tool-agent assignments for tenant")
            except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
                logger.error(f"Failed to load tool assignments: {e}")
                raise

            # Load user-created tools from tools table
            try:
                from framework.services.tool_service import (
                    ToolService,
                    UnencryptedToolCredentialsError,
                    tool_runtime_from_data,
                )

                user_tools = await ToolService.list_tools(include_system=False)

                if user_tools:
                    for tool_data in user_tools:
                        try:
                            tool = tool_runtime_from_data(tool_data)
                            self._user_tools[tool.name] = tool
                        except UnencryptedToolCredentialsError as e:
                            # Stale row from before the encryption marker was
                            # introduced. Skip with a warning so the operator
                            # can re-save the tool to migrate it; do not
                            # conflate with genuine ciphertext corruption.
                            logger.warning(f"Skipping user tool {tool_data.name} with unencrypted credentials: {e}")
                            continue
                        except (ValueError, TypeError, RuntimeError) as e:
                            logger.error(f"Failed to load user tool {tool_data.name}: {e}")
                            continue

                    logger.debug(f"Loaded {len(self._user_tools)} user-created tools for tenant")
            except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
                logger.warning(f"Error loading user tools: {e}")
                raise

            self._loaded = True

    async def sync_decorator_targets_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Sync decorator-defined tools and refresh this state's assignments."""
        return await self._sync_decorator_targets_to_db(db, raise_on_error=raise_on_error)

    async def _sync_decorator_targets_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """
        Sync code-based tool definitions and agent assignments to the DB.

        Decorators (@tool) define system tools and their initial assignments. This:
        1. Inserts new system tools and updates system-owned fields
           (description, configuration) on existing system tools.
           User-created tools with the same name are never overwritten.
        2. Upserts seed-owned defaults without overwriting user-owned rows
        3. Deactivates system tools removed from code (is_system_tool=true only)

        User-created tools (is_system_tool=false) are never touched.
        This is an idempotent convergence step; callers may invoke it whenever
        tenant registry state is loaded or invalidated.
        """
        from framework.registry import tool_registry
        from framework.tools.discovery import import_tool_modules

        discovery = import_tool_modules("tools", raise_on_failure=raise_on_error)
        if discovery.failed_modules:
            logger.warning(
                "Skipping decorator tool sync because tool discovery was incomplete",
                data={"failed_modules": discovery.failed_modules},
            )
            return 0

        all_tools, all_targets, all_role_targets = tool_registry._code_tool_snapshot()

        try:
            import json

            from sqlalchemy import text

            from framework.agents.agent_factory import AgentFactory
            from framework.agents.sub_agent import SubAgent

            active_tool_names = set(all_tools.keys())

            async with db.async_session_factory() as session:
                result = await session.execute(text("SELECT id, name FROM agents WHERE is_active = true"))
                agent_name_to_id = {row.name: str(row.id) for row in result.fetchall()}
                sub_agent_rows = await session.execute(
                    text("""
                        SELECT DISTINCT child.name
                        FROM agent_subagents rel
                        JOIN agents child ON child.id = rel.child_id
                        JOIN agents parent ON parent.id = rel.parent_id
                        WHERE rel.is_active = true
                          AND child.is_active = true
                          AND parent.is_active = true
                    """)
                )
                system_sub_agent_names = {
                    name for name, cls in AgentFactory.list_implementations().items() if issubclass(cls, SubAgent)
                }
                sub_agent_names = {row.name for row in sub_agent_rows.fetchall()} | (
                    system_sub_agent_names & set(agent_name_to_id)
                )
                root_agent_names = set(agent_name_to_id) - sub_agent_names
                expanded_targets: dict[str, set[str]] = {}
                for tool_name in all_tools:
                    targets = set(all_targets.get(tool_name, set()))
                    role_targets = all_role_targets.get(tool_name, set())
                    if ExecutionType.SUB_AGENT.value in role_targets:
                        targets.update(sub_agent_names)
                    if ExecutionType.AGENT.value in role_targets:
                        targets.update(root_agent_names)
                    if not targets and tool_name not in all_targets and not role_targets:
                        targets.update(agent_name_to_id)
                    expanded_targets[tool_name] = targets

                await acquire_locks(
                    session,
                    [
                        *(agent_lock_key(agent_id) for agent_id in agent_name_to_id.values()),
                        *(tool_lock_key(tool_name) for tool_name in all_tools),
                    ],
                )

                # --- Upsert tool metadata ---
                tools_synced = 0
                for tool_name, tool in all_tools.items():
                    runtime_visibility = _tool_runtime_visibility(tool)
                    runtime_visible_tool = runtime_visibility != TOOL_RUNTIME_VISIBILITY_ALWAYS
                    approval_config = getattr(tool, "approval_config", None)
                    approval_payload = (
                        approval_config.model_dump()
                        if approval_config is not None and hasattr(approval_config, "model_dump")
                        else None
                    )
                    config_payload = {
                        # ``display_name`` is the decorator-time default
                        # persisted alongside the tool config so the
                        # tenant DB can rehydrate a Tool without the
                        # Python class. Read back via
                        # :func:`framework.services.tool_service.tool_runtime_from_data`.
                        "display_name": getattr(tool, "label", None),
                        "tags": getattr(tool, "tags", []),
                        "group": getattr(tool, "group", None),
                        "icon": getattr(tool, "icon", None),
                        "icon_type": getattr(tool, "icon_type", None),
                        "icon_color": getattr(tool, "icon_color", None),
                        "icon_variant": getattr(tool, "icon_variant", None),
                        "animation_type": getattr(tool, "animation_type", None),
                        "source_type": getattr(tool, "source_type", None),
                        "show_prompt_to_user": getattr(tool, "show_prompt_to_user", False),
                        "show_in_timeline": getattr(tool, "show_in_timeline", True),
                        "show_in_panel": getattr(tool, "show_in_panel", False),
                        "evictable": bool(getattr(tool, "evictable", False)),
                        "auth": tool.auth,
                        "supports_async": tool.supports_async,
                        "runtime_visibility": runtime_visibility,
                        "integration_dependencies": integration_dependencies_to_dicts(
                            getattr(tool, "integration_dependencies", ()),
                            include_runtime_only=True,
                        ),
                        "require_approval": bool(approval_config and getattr(approval_config, "enabled", False)),
                        "approval_timeout": getattr(approval_config, "timeout_seconds", 300),
                        "approval_config": approval_payload,
                    }
                    config = json.dumps(config_payload, default=str)
                    result = await session.execute(
                        text(_SYSTEM_TOOL_UPSERT_SQL),
                        {
                            "name": tool_name,
                            "description": tool.description or f"Tool: {tool_name}",
                            "config": config,
                            "runtime_visible_tool": runtime_visible_tool,
                        },
                    )
                    tools_synced += result.rowcount or 0

                system_tool_rows = await session.execute(
                    text("""
                        SELECT id::text, name FROM tools
                        WHERE is_system_tool = true
                          AND is_active = true
                          AND name = ANY(:active_names)
                    """),
                    {"active_names": list(active_tool_names)},
                )
                active_system_tools = {row.name: row.id for row in system_tool_rows.fetchall()}
                active_system_tool_names = set(active_system_tools)

                customized_agent_rows = await session.execute(
                    text("""
                        SELECT DISTINCT a.name
                        FROM agents a
                        JOIN agent_tools at ON at.agent_id = a.id
                        WHERE a.is_active = true
                          AND at.assignment_source = :assignment_source
                    """),
                    {"assignment_source": USER_ASSIGNMENT_SOURCE},
                )
                customized_agent_names = {row.name for row in customized_agent_rows.fetchall()}

                # --- Upsert agent_tools assignments ---
                assignments_synced = 0
                for tool_name, agent_names in expanded_targets.items():
                    if tool_name not in active_system_tool_names:
                        continue
                    for agent_name in agent_names:
                        # Any user-owned row marks this agent's assignments as
                        # customized. Existing user rows remain exact, and newly
                        # introduced defaults must not expand that selection.
                        if agent_name in customized_agent_names:
                            continue
                        agent_id = agent_name_to_id.get(agent_name)
                        if not agent_id:
                            continue
                        result = await session.execute(
                            text("""
                                INSERT INTO agent_tools (
                                    agent_id, tool_id, config, is_active, assignment_source
                                )
                                VALUES (
                                    :agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, true, :assignment_source
                                )
                                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                                    config = COALESCE(agent_tools.config, '{}'::jsonb) - 'disabled_reason',
                                    is_active = true,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE agent_tools.assignment_source = :assignment_source
                            """),
                            {
                                "agent_id": agent_id,
                                "tool_id": active_system_tools[tool_name],
                                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                            },
                        )
                        assignments_synced += result.rowcount or 0

                # --- Prune stale seed defaults for tools that moved between agents ---
                # User-owned rows are the post-creation authority and are never
                # changed by decorator convergence.
                reassignments_pruned = 0
                for tool_name in active_system_tool_names:
                    agent_names = expanded_targets[tool_name]
                    result = await session.execute(
                        text("""
                            DELETE FROM agent_tools at
                            USING agents a, tools t
                            WHERE at.agent_id = a.id
                              AND at.tool_id = t.id
                              AND t.name = :tool_name
                              AND at.assignment_source = :assignment_source
                              AND NOT (a.name = ANY(CAST(:valid_agent_names AS text[])))
                        """),
                        {
                            "tool_name": tool_name,
                            "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                            "valid_agent_names": sorted(agent_names),
                        },
                    )
                    reassignments_pruned += result.rowcount or 0

                # --- Prune system tools removed from code ---
                tools_pruned = 0
                assignments_pruned = 0
                stale_rows = await session.execute(
                    text("""
                        SELECT name FROM tools
                        WHERE is_system_tool = true AND is_active = true
                          AND NOT (name = ANY(:active_names))
                    """),
                    {"active_names": list(active_tool_names)},
                )
                stale_names = [row.name for row in stale_rows.fetchall()]

                if stale_names:
                    await acquire_locks(
                        session,
                        [tool_lock_key(tool_name) for tool_name in stale_names],
                    )
                    result = await session.execute(
                        text("""
                            UPDATE tools
                            SET
                                is_active = false,
                                updated_at = CURRENT_TIMESTAMP,
                                configuration = jsonb_set(
                                    COALESCE(configuration, '{}'::jsonb),
                                    '{disabled_reason}',
                                    '"removed_from_code"'::jsonb,
                                    true
                                )
                            WHERE is_system_tool = true AND is_active = true
                              AND name = ANY(:stale_names)
                        """),
                        {"stale_names": stale_names},
                    )
                    tools_pruned = result.rowcount or 0

                    result = await session.execute(
                        text("""
                            DELETE FROM agent_tools
                            WHERE tool_id IN (SELECT id FROM tools WHERE name = ANY(:stale_names))
                              AND assignment_source = :assignment_source
                        """),
                        {
                            "stale_names": stale_names,
                            "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                        },
                    )
                    assignments_pruned = result.rowcount or 0

                await session.commit()

            await self._load_tool_assignments_from_db(db)
            self._decorator_sync_complete = True
            sync_count = tools_synced + assignments_synced + tools_pruned + assignments_pruned + reassignments_pruned

            parts = []
            if tools_synced:
                parts.append(f"{tools_synced} tool definitions")
            if assignments_synced:
                parts.append(f"{assignments_synced} agent assignments")
            if tools_pruned:
                parts.append(f"{tools_pruned} stale tools deactivated")
            if assignments_pruned:
                parts.append(f"{assignments_pruned} stale assignments deactivated")
            if reassignments_pruned:
                parts.append(f"{reassignments_pruned} moved-tool assignments deactivated")
            if parts:
                logger.debug(f"Auto-synced tools to DB: {', '.join(parts)}")
            return sync_count
        except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
            logger.warning(f"Failed to sync decorator tools to DB: {e}")
            if raise_on_error:
                raise
            return 0

    def _resolve_effective_tools_for_agent(
        self,
        agent_name: str,
        *,
        code_tools: Mapping[str, Tool],
    ) -> list[Tool]:
        """
        Return active catalog tools assigned to the agent.

        Decorator targets only create seed-owned initial rows. Once persisted,
        ``agent_tools`` is the sole assignment authority for both system and
        user-created tools.
        """
        available_tools = []

        # The assignment snapshot already joins active catalog rows, so an
        # active assignment is the complete runtime authority for code tools.
        for tool_name, tool in code_tools.items():
            if agent_name in self._tenant_active_assignments.get(tool_name, set()):
                available_tools.append(tool)

        # Add user-created tools only when actively assigned to this agent.
        for tool_name, tool in self._user_tools.items():
            target_agents = self._tenant_active_assignments.get(tool_name, set())
            if agent_name in target_agents:
                available_tools.append(tool)

        return available_tools

    def get_user_tool(self, name: str) -> Tool | None:
        """Get a user-created tool by name."""
        return self._user_tools.get(name)

    def list_user_tools(self) -> list[Tool]:
        """Get all user-created tools for this tenant."""
        return list(self._user_tools.values())

    def active_tool_assignment_count(self) -> int:
        """Return the number of active tenant DB tool-agent assignment rows cached in memory."""
        return sum(len(agents) for agents in self._tenant_active_assignments.values())

    def invalidate(self) -> None:
        """Mark state as stale so it reloads on next access."""
        self._loaded = False
        self._decorator_sync_complete = False
        self._tenant_active_assignments.clear()
        self._user_tools.clear()


class GlobalToolRegistry:
    """
    Global registry for shared tool instances.

    Prevents tool duplication by maintaining shared instances across all agents.
    Each tool function gets exactly one Tool instance, shared across all agents that need it.

    Features:
    - Shared tool instances prevent memory waste and duplication logs
    - Built-in capability tools are gated by enable_* flags on agent config
    - Thread-safe registration and retrieval
    - Support for agent-specific tool targeting via TenantToolState
    """

    def __init__(self):
        self._tools_by_name: dict[str, Tool] = {}
        self._tools_by_id: dict[str, Tool] = {}
        # Global code-based tool targets (from @tool(agent="X") decorators).
        # These are populated at import time and are the same for all tenants.
        self._decorator_declared_targets: dict[str, set[str]] = defaultdict(set)  # tool_name -> agent_names
        self._decorator_declared_role_targets: dict[str, set[str]] = defaultdict(set)  # tool_name -> role values
        # ``planning`` is a normal MainAgent/SlackAgent tool (decorator-targeted,
        # catalog-disablable). ``reflection`` is the only true capability tool:
        # it has no LLM-callable tool and is gated purely by ``enable_reflection``.
        self._capability_tools: set[str] = {"reflection"}
        # Sub-agent name -> evictable flag, populated by @sub_agent at decoration time.
        # Held alongside _tools_by_name (not inside it) so the DB-sync to the
        # ``tools`` table doesn't accidentally treat sub-agents as system tools.
        self._sub_agent_evictability: dict[str, bool] = {}
        self._tool_registration_hooks: list[ToolRegistrationHook] = []
        self._lock = threading.RLock()

        # Tenant-keyed state: {tenant_key: TenantToolState}
        self._tenant_states: dict[str, TenantToolState] = {}
        self._tenant_lock = threading.RLock()

        logger.debug("GlobalToolRegistry initialized")

    def add_tool_registration_hook(self, hook: ToolRegistrationHook) -> None:
        """Add a fast callback that runs after tool registration.

        Hooks must be idempotent: replay paths may run them more than once for
        the same registered tool when another registry updates tool metadata.
        """
        with self._lock:
            if hook in self._tool_registration_hooks:
                return
            self._tool_registration_hooks.append(hook)
            existing_tools = tuple(self._tools_by_name.values())

        for tool in existing_tools:
            hook(tool)

    def replay_tool_registration_hooks(self, tool_name: str) -> None:
        """Re-run registered hooks for one already-registered tool."""
        with self._lock:
            tool = self._tools_by_name.get(tool_name)
            hooks = tuple(self._tool_registration_hooks)

        if tool is None:
            return
        for hook in hooks:
            hook(tool)

    def _run_tool_registration_hooks(self, tool: Tool) -> None:
        with self._lock:
            hooks = tuple(self._tool_registration_hooks)

        for hook in hooks:
            hook(tool)

    def register_tool(
        self,
        tool: Tool,
        target_agents: list[str] | None = None,
        target_agent_roles: set[str] | None = None,
    ) -> Tool:
        """
        Register a tool in the global registry.

        If a tool with the same name already exists, returns the existing instance
        to ensure shared usage across all agents.

        Args:
            tool: Tool instance to register
            target_agents: List of agent names this tool should be available to
            target_agent_roles: ExecutionType role values this tool should be available to

        Returns:
            The registered tool instance (may be existing if name matches)
        """
        registered_tool: Tool
        with self._lock:
            tool_name = tool.name

            if tool_name in self._tools_by_name:
                existing_tool = self._tools_by_name[tool_name]
                existing_key = _tool_implementation_key(existing_tool)
                new_key = _tool_implementation_key(tool)
                if existing_key != new_key or (existing_key is None and existing_tool.id != tool.id):
                    raise ValueError(
                        f"Conflicting tool registration for '{tool_name}'. "
                        f"Existing implementation={existing_key}, new implementation={new_key}"
                    )
                logger.debug(
                    f"Tool '{tool_name}' already registered, returning existing instance (ID: {existing_tool.id})"
                )

                # Update target agents for existing tool
                if target_agents:
                    self._decorator_declared_targets[tool_name].update(target_agents)
                if target_agent_roles:
                    self._decorator_declared_role_targets[tool_name].update(target_agent_roles)

                registered_tool = existing_tool

            else:
                if tool.id in self._tools_by_id:
                    existing_by_id = self._tools_by_id[tool.id]
                    if existing_by_id.name != tool_name:
                        raise ValueError(
                            f"Conflicting tool ID registration for '{tool.id}'. "
                            f"Existing name={existing_by_id.name}, new name={tool_name}"
                        )

                # Register new tool
                self._tools_by_name[tool_name] = tool
                self._tools_by_id[tool.id] = tool

                # Set target agents
                if target_agents:
                    self._decorator_declared_targets[tool_name].update(target_agents)
                if target_agent_roles:
                    self._decorator_declared_role_targets[tool_name].update(target_agent_roles)

                target_summary = target_agents or sorted(target_agent_roles or []) or "all"
                logger.debug(f"Registered new tool '{tool_name}' (ID: {tool.id}) for agents: {target_summary}")
                registered_tool = tool

        self._run_tool_registration_hooks(registered_tool)
        return registered_tool

    def get_tool(self, name_or_id: str) -> Tool | None:
        """Get a tool by name or ID."""
        with self._lock:
            # Try by name first
            if name_or_id in self._tools_by_name:
                return self._tools_by_name[name_or_id]

            # Try by ID
            if name_or_id in self._tools_by_id:
                return self._tools_by_id[name_or_id]

            return None

    def register_sub_agent_evictability(self, sub_agent_name: str, evictable: bool) -> None:
        """Record a sub-agent's evictable flag for the hydration sweep.

        Called from ``@sub_agent`` at decoration time. Sub-agents satisfy the
        tool-protocol surface but are tracked separately from ``_tools_by_name``
        so they don't get inserted into the ``tools`` DB table by the
        decorator-target sync.
        """
        with self._lock:
            self._sub_agent_evictability[sub_agent_name] = evictable

    def is_evictable(self, tool_name: str, tenant_id: str | None = None) -> bool:
        """Whether the named tool or sub-agent's response payload is evictable.

        Resolves three sources in order:
        1. ``@tool``-decorator tools registered in ``_tools_by_name``.
        2. ``@sub_agent``-decorator sub-agents tracked in
           ``_sub_agent_evictability`` (kept separate from ``_tools_by_name`` so
           they don't get persisted into the ``tools`` DB table).
        3. When ``tenant_id`` is supplied, the tenant's user-created tools
           cached on ``TenantToolState._user_tools``. The tenant lookup is
           sync-only — it inspects the in-memory state, never triggers a DB
           load.

        Callers that omit ``tenant_id`` get a global-only check (used by tests
        and any legacy call site without a tenant). Real callers (the hydration
        sweep) pass the active tenant.
        """
        with self._lock:
            global_tool = self._tools_by_name.get(tool_name)
            if global_tool is not None and global_tool.evictable:
                return True
            if self._sub_agent_evictability.get(tool_name, False):
                return True

        if tenant_id is None:
            return False

        with self._tenant_lock:
            state = self._tenant_states.get(tenant_id)
        if state is None:
            return False
        user_tool = state.get_user_tool(tool_name)
        return user_tool is not None and bool(user_tool.evictable)

    def get_code_tools_for_agent(self, agent_name: str, *, agent_role: Any = None) -> list[Tool]:
        """
        Get all code-based tools available to a specific agent.

        Uses decorator-declared targets only, ignoring tenant disables and user-created tools.
        Runtime agent construction should prefer get_effective_tools_for_agent() after tenant state is available.

        Args:
            agent_name: Name of the agent

        Returns:
            List of Tool instances available to this agent
        """
        with self._lock:
            available_tools = []

            for tool_name, tool in self._tools_by_name.items():
                if tool_name in self._capability_tools:
                    continue
                # Check if tool is targeted to this agent or has no specific target
                target_agents = self._decorator_declared_targets.get(tool_name, set())
                target_roles = self._decorator_declared_role_targets.get(tool_name, set())

                if _tool_targets_agent(
                    agent_name=agent_name,
                    agent_role=agent_role,
                    target_agents=target_agents,
                    target_roles=target_roles,
                ):
                    available_tools.append(tool)

            return available_tools

    def _code_tool_snapshot(self) -> tuple[dict[str, Tool], dict[str, set[str]], dict[str, set[str]]]:
        """Return copied assignable code-tool state for tenant-aware resolution."""
        with self._lock:
            tools = {name: tool for name, tool in self._tools_by_name.items() if name not in self._capability_tools}
            return (
                tools,
                {name: set(targets) for name, targets in self._decorator_declared_targets.items() if name in tools},
                {
                    name: set(targets)
                    for name, targets in self._decorator_declared_role_targets.items()
                    if name in tools
                },
            )

    async def get_tenant_state(self) -> TenantToolState:
        """
        Get or create the TenantToolState for the current tenant.

        Lazily loads tool-agent assignments and user tools from the
        current tenant's database on first access.

        Returns:
            TenantToolState for the current tenant
        """
        tenant_key = get_current_tenant() or "_default"

        with self._tenant_lock:
            if tenant_key not in self._tenant_states:
                self._tenant_states[tenant_key] = TenantToolState()

        state = self._tenant_states[tenant_key]
        await state.ensure_loaded()
        return state

    async def sync_decorator_targets_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Explicitly converge code-defined tool rows/assignments for the current tenant."""
        tenant_key = get_current_tenant() or "_default"

        with self._tenant_lock:
            if tenant_key not in self._tenant_states:
                self._tenant_states[tenant_key] = TenantToolState()
            state = self._tenant_states[tenant_key]

        return await state.sync_decorator_targets_to_db(db, raise_on_error=raise_on_error)

    async def get_effective_tools_for_agent(self, agent_name: str) -> list[Tool]:
        """
        Get all tools available to an agent in the current tenant.

        Combines global code-based tools with tenant-specific assignments
        and user-created tools.

        Args:
            agent_name: Name of the agent

        Returns:
            List of Tool instances available to this agent for the current tenant
        """
        tenant_state = await self.get_tenant_state()
        code_tools, _, _ = self._code_tool_snapshot()
        tools = tenant_state._resolve_effective_tools_for_agent(
            agent_name,
            code_tools=code_tools,
        )
        from framework.integrations.availability import filter_required_integration_tools

        return await filter_required_integration_tools(tools, tenant_id=get_current_tenant())

    def invalidate_tenant_state(self, global_invalidation: bool = False) -> None:
        """
        Invalidate tenant tool state so it reloads from DB on next access.

        Args:
            global_invalidation: If True, invalidate all tenants. Otherwise just current tenant.
        """
        with self._tenant_lock:
            if global_invalidation:
                for state in self._tenant_states.values():
                    state.invalidate()
                self._tenant_states.clear()
                logger.debug("Invalidated all tenant tool states")
            else:
                tenant_key = get_current_tenant() or "_default"
                state = self._tenant_states.pop(tenant_key, None)
                if state:
                    state.invalidate()
                logger.debug(f"Invalidated tenant tool state for '{tenant_key}'")

    def list_all_tools(self) -> list[Tool]:
        """Get all registered code-based tools."""
        with self._lock:
            return list(self._tools_by_name.values())

    async def list_tenant_tools(self) -> list[Tool]:
        """Get the current tenant's catalog tools, including user-created tools."""
        tenant_state = await self.get_tenant_state()
        with self._lock:
            all_tools = list(self._tools_by_name.values())
        # Add user tools that aren't already in code tools
        code_names = {t.name for t in all_tools}
        for tool in tenant_state.list_user_tools():
            if tool.name not in code_names:
                all_tools.append(tool)
        return all_tools

    def is_capability_tool(self, tool_name: str) -> bool:
        """Check if a tool is a capability tool."""
        return tool_name in self._capability_tools

    def get_decorator_tool_target_agents(self, tool_name: str) -> set[str]:
        """Return decorator-declared target agents for a code-defined tool."""
        with self._lock:
            return set(self._decorator_declared_targets.get(tool_name, set()))

    def get_decorator_tool_target_agent_roles(self, tool_name: str) -> set[str]:
        """Return decorator-declared target agent roles for a code-defined tool."""
        with self._lock:
            return set(self._decorator_declared_role_targets.get(tool_name, set()))

    def get_capability_tools(self) -> dict[str, Tool]:
        """Get all capability tools."""
        with self._lock:
            capability_tools = {}
            for name in self._capability_tools:
                if name in self._tools_by_name:
                    capability_tools[name] = self._tools_by_name[name]
            return capability_tools

    def clear(self) -> None:
        """Clear all registered tools (useful for testing)."""
        with self._lock:
            self._tools_by_name.clear()
            self._tools_by_id.clear()
            self._decorator_declared_targets.clear()
            self._decorator_declared_role_targets.clear()
            self._sub_agent_evictability.clear()
        with self._tenant_lock:
            self._tenant_states.clear()
        logger.debug("GlobalToolRegistry cleared")

    def get_stats(self) -> dict[str, Any]:
        """Get registry statistics."""
        with self._lock:
            stats = {
                "total_tools": len(self._tools_by_name),
                "capability_tools": len(self._capability_tools & set(self._tools_by_name.keys())),
                "tools_with_targets": sum(
                    1
                    for name in set(self._decorator_declared_targets) | set(self._decorator_declared_role_targets)
                    if self._decorator_declared_targets.get(name) or self._decorator_declared_role_targets.get(name)
                ),
                "tool_names": list(self._tools_by_name.keys()),
            }
        with self._tenant_lock:
            stats["tenant_states_cached"] = len(self._tenant_states)
        return stats


# Global instance
tool_registry = GlobalToolRegistry()
