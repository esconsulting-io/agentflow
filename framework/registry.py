"""
Framework Registry

This module provides centralized registration for tool definitions.
It maintains shared instances to prevent duplication.

Tool state is split into two layers:
1. GlobalToolRegistry — holds code-based tool instances (from @tool decorators).
   These are identical across all tenants.
2. TenantToolState — holds per-tenant tool-agent assignments and user-created tools.
   Loaded lazily from the tenant's database on first access.

Decorators (@tool) are the source of truth for system tool definitions. The
consumer-owned bundled agent manifest is the source of initial assignments.
On first tenant access, TenantToolState loads assignments and syncs tool
metadata and defaults when runtime catalog sync is enabled.
Persisted ``agent_tools`` rows are the runtime assignment
authority; user-owned rows are never rewritten by later convergence.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Mapping
import threading
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from config.settings import AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED
from framework.database.connection import get_current_tenant
from framework.guardrails.config import validate_guardrail_config
from framework.guardrails.definition import GuardrailDefinition
from framework.logging.enhanced_logger import get_logger
from framework.services.agent_resource_tool_requirements import lock_catalog_resource_assignments
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE
from framework.tools.integration_dependencies import integration_dependencies_to_dicts
from framework.tools.retired import RETIRED_TOOLS
from framework.tools.tool import TOOL_RUNTIME_VISIBILITY_ALWAYS, TOOL_RUNTIME_VISIBILITY_VALUES, Tool

logger = get_logger()

ToolRegistrationHook = Callable[[Tool], None]

# The proposed configuration for a system-tool convergence: the registered definition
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
        WHEN EXCLUDED.configuration->>'runtime_visibility' IS DISTINCT FROM 'always' THEN true
        WHEN tools.configuration->>'disabled_reason' = 'removed_from_code' THEN true
        ELSE tools.is_active
    END
"""
_SYSTEM_TOOL_UPSERT_SQL = f"""
    INSERT INTO tools (id, name, description, configuration, source, is_active)
    SELECT gen_random_uuid(), spec.name, spec.description, spec.configuration, 'system', true
    FROM jsonb_to_recordset(CAST(:specs AS jsonb))
        AS spec(name text, description text, configuration jsonb)
    ON CONFLICT (name) DO UPDATE SET
        description = EXCLUDED.description,
        configuration = {_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL},
        is_active = {_SYSTEM_TOOL_IS_ACTIVE_SQL},
        updated_at = CURRENT_TIMESTAMP
    WHERE tools.source = 'system'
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
        # ``sync_system_tools_to_db`` refreshes assignments as part of its
        # convergence contract. Keep that result so startup bootstrap does not
        # immediately repeat the same full sync when lazy state loading begins.
        self._system_tool_sync_complete: bool = False
        self._load_lock = asyncio.Lock()
        self._system_tool_sync_lock = asyncio.Lock()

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

            if not self._system_tool_sync_complete:
                if AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
                    await self.ensure_system_tools_synced(db, raise_on_error=True)
                else:
                    await self._load_tool_assignments_from_db(db)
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
                            if not tool_data.runtime_available:
                                continue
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

    async def sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Sync system tool definitions and bundled assignment defaults."""
        return await self._sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def ensure_system_tools_synced(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Converge system tools once until this tenant state is invalidated."""
        if self._system_tool_sync_complete:
            return 0

        async with self._system_tool_sync_lock:
            if self._system_tool_sync_complete:
                return 0
            return await self.sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def _sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """
        Sync code-based tool definitions and agent assignments to the DB.

        Tool decorators define system tools; the bundled agent manifest defines initial assignments. This:
        1. Inserts new system tools and updates system-owned fields
           (description, configuration) on existing system tools.
           User-created tools with the same name are never overwritten.
        2. Upserts seed-owned defaults without overwriting user-owned rows
        3. Deactivates system tools removed from code (source='system' only)

        Non-system tools are never touched.
        This is an idempotent convergence step; callers may invoke it whenever
        tenant registry state is loaded or invalidated.
        """
        from framework.registry import tool_registry
        from framework.tools.discovery import import_tool_modules

        discovery = import_tool_modules("tools", raise_on_failure=raise_on_error)
        if discovery.failed_modules:
            logger.warning(
                "Skipping system tool sync because tool discovery was incomplete",
                data={"failed_modules": discovery.failed_modules},
            )
            return 0

        all_tools = tool_registry._code_tool_snapshot()

        try:
            import json

            from sqlalchemy import text

            from agents.tool_defaults import get_system_agent_tool_defaults, validate_system_agent_tool_defaults

            active_tool_names = set(all_tools.keys())
            validate_system_agent_tool_defaults(active_tool_names)
            system_agent_tool_defaults = get_system_agent_tool_defaults()

            async with db.async_session_factory() as session:
                result = await session.execute(text("SELECT id, name FROM agents WHERE is_active = true"))
                agent_name_to_id = {row.name: str(row.id) for row in result.fetchall()}
                default_consumers_by_tool = {
                    tool_name: {
                        agent_name
                        for agent_name, default_names in system_agent_tool_defaults.items()
                        if tool_name in default_names and agent_name in agent_name_to_id
                    }
                    for tool_name in all_tools
                }

                await lock_catalog_resource_assignments(session, tool_names=default_consumers_by_tool.keys())
                await acquire_locks(
                    session,
                    [
                        *(agent_lock_key(agent_id) for agent_id in agent_name_to_id.values()),
                        *(tool_lock_key(tool_name) for tool_name in all_tools),
                    ],
                )

                # --- Upsert tool metadata ---
                tools_synced = 0
                tool_specs = []
                for tool_name, tool in all_tools.items():
                    runtime_visibility = _tool_runtime_visibility(tool)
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
                        "timeline_source": getattr(tool, "timeline_source", None),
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
                        "approval_timeout": getattr(approval_config, "timeout_seconds", None),
                        "approval_config": approval_payload,
                    }
                    tool_specs.append(
                        {
                            "name": tool_name,
                            "description": tool.description or f"Tool: {tool_name}",
                            "configuration": config_payload,
                        }
                    )
                for offset in range(0, len(tool_specs), 256):
                    result = await session.execute(
                        text(_SYSTEM_TOOL_UPSERT_SQL),
                        {"specs": json.dumps(tool_specs[offset : offset + 256], default=str)},
                    )
                    tools_synced += result.rowcount or 0

                system_tool_rows = await session.execute(
                    text("""
                        SELECT id::text, name FROM tools
                        WHERE source = 'system'
                          AND is_active = true
                          AND name = ANY(:active_names)
                    """),
                    {"active_names": list(active_tool_names)},
                )
                active_system_tools = {row.name: row.id for row in system_tool_rows.fetchall()}
                active_system_tool_names = set(active_system_tools)

                # Adopt catalog identity for the code-defined instances. Their
                # generated ids are process-local, so without this a scoped
                # resource binding - which references the catalog row - can
                # never match the tool it is meant to govern.
                for tool_name, catalog_id in active_system_tools.items():
                    instance = all_tools.get(tool_name)
                    binder = getattr(instance, "bind_catalog_id", None)
                    if callable(binder):
                        binder(str(catalog_id))

                # Preserve user decisions and KB-owned grants. Unchanged defaults
                # keep their timestamps so a convergence does not invalidate runtimes.
                desired_assignments = [
                    {"agent_id": agent_name_to_id[agent_name], "tool_id": active_system_tools[tool_name]}
                    for tool_name, agent_names in default_consumers_by_tool.items()
                    if tool_name in active_system_tool_names
                    for agent_name in sorted(agent_names)
                ]
                assignments_synced = 0
                for offset in range(0, len(desired_assignments), 256):
                    result = await session.execute(
                        text("""
                            INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                            SELECT desired.agent_id, desired.tool_id, '{}'::jsonb, true, :assignment_source
                            FROM jsonb_to_recordset(CAST(:assignments AS jsonb))
                                AS desired(agent_id text, tool_id uuid)
                            ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                                config = COALESCE(agent_tools.config, '{}'::jsonb)
                                    - 'disabled_reason' - '_managed_by_kb_capability',
                                is_active = true,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE agent_tools.assignment_source = :assignment_source
                              AND agent_tools.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                              AND COALESCE(agent_tools.config, '{}'::jsonb)->>'_managed_by_kb_capability'
                                  IS DISTINCT FROM 'true'
                              AND (agent_tools.is_active IS DISTINCT FROM true
                                   OR agent_tools.config IS DISTINCT FROM (
                                       COALESCE(agent_tools.config, '{}'::jsonb)
                                       - 'disabled_reason' - '_managed_by_kb_capability'))
                        """),
                        {
                            "assignments": json.dumps(desired_assignments[offset : offset + 256]),
                            "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                        },
                    )
                    assignments_synced += result.rowcount or 0

                result = await session.execute(
                    text("""
                        DELETE FROM agent_tools at USING tools t
                        WHERE at.tool_id = t.id AND t.source = 'system' AND t.name = ANY(:active_names)
                          AND t.is_active = true AND at.assignment_source = :assignment_source
                          AND COALESCE(at.config, '{}'::jsonb)->>'_managed_by_kb_capability' IS DISTINCT FROM 'true'
                          AND at.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                          AND NOT EXISTS (
                              SELECT 1 FROM jsonb_to_recordset(CAST(:assignments AS jsonb))
                                  AS desired(agent_id text, tool_id uuid)
                              WHERE desired.agent_id = at.agent_id AND desired.tool_id = at.tool_id)
                    """),
                    {
                        "active_names": list(active_tool_names),
                        "assignments": json.dumps(desired_assignments),
                        "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                    },
                )
                reassignments_pruned = result.rowcount or 0

                # --- Prune system tools removed from code ---
                tools_pruned = 0
                assignments_pruned = 0
                stale_rows = await session.execute(
                    text("""
                        SELECT name FROM tools
                        WHERE source = 'system' AND is_active = true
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
                            WHERE source = 'system' AND is_active = true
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
                              AND COALESCE(config, '{}'::jsonb)->>'_managed_by_kb_capability' IS DISTINCT FROM 'true'
                        """),
                        {
                            "stale_names": stale_names,
                            "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                        },
                    )
                    assignments_pruned = result.rowcount or 0

                await session.commit()

            await self._load_tool_assignments_from_db(db)
            self._system_tool_sync_complete = True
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
            logger.warning(f"Failed to sync system tools to DB: {e}")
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

        The bundled consumer manifest only creates seed-owned initial rows. Once persisted,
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
            consuming_agents = self._tenant_active_assignments.get(tool_name, set())
            if agent_name in consuming_agents:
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
        self._system_tool_sync_complete = False
        self._tenant_active_assignments.clear()
        self._user_tools.clear()


class GlobalToolRegistry:
    """
    Global registry for shared tool instances.

    Prevents tool duplication by maintaining shared instances across all agents.
    Each tool function gets exactly one Tool instance, shared across all agents that need it.

    Features:
    - Shared tool instances prevent memory waste and duplication logs
    - Thread-safe registration and retrieval
    - Tenant-specific assignment resolution via TenantToolState
    """

    def __init__(self):
        self._tools_by_name: dict[str, Tool] = {}
        self._tools_by_id: dict[str, Tool] = {}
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

    def register_tool(self, tool: Tool) -> Tool:
        """
        Register a tool in the global registry.

        If a tool with the same name already exists, returns the existing instance
        to ensure shared usage across all agents.

        Args:
            tool: Tool instance to register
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

                logger.debug(f"Registered new tool '{tool_name}' (ID: {tool.id})")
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
        system-tool sync.
        """
        with self._lock:
            self._sub_agent_evictability[sub_agent_name] = evictable

    def is_evictable(self, tool_name: str, tenant_id: str | None = None) -> bool:
        """Whether the named tool or sub-agent's response payload is evictable.

        Resolves four sources in order:
        1. ``@tool``-decorator tools registered in ``_tools_by_name``.
        2. ``@sub_agent``-decorator sub-agents tracked in
           ``_sub_agent_evictability`` (kept separate from ``_tools_by_name`` so
           they don't get persisted into the ``tools`` DB table).
        3. When ``tenant_id`` is supplied, the tenant's user-created tools
           cached on ``TenantToolState._user_tools``. The tenant lookup is
           sync-only — it inspects the in-memory state, never triggers a DB
           load.
        4. ``RETIRED_TOOLS``: a retired tool keeps its flag so payloads stored
           before retirement stay evictable.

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

        if tenant_id is not None:
            with self._tenant_lock:
                state = self._tenant_states.get(tenant_id)
            user_tool = state.get_user_tool(tool_name) if state is not None else None
            if user_tool is not None:
                return bool(user_tool.evictable)

        return tool_name in RETIRED_TOOLS

    def _code_tool_snapshot(self) -> dict[str, Tool]:
        """Return copied code-tool definitions for tenant-aware resolution."""
        with self._lock:
            return dict(self._tools_by_name)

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

    async def sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Explicitly converge system tool rows and bundled defaults for the current tenant."""
        tenant_key = get_current_tenant() or "_default"

        with self._tenant_lock:
            if tenant_key not in self._tenant_states:
                self._tenant_states[tenant_key] = TenantToolState()
            state = self._tenant_states[tenant_key]

        return await state.sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def reload_tenant_assignments(self, db: Any) -> None:
        """Re-read the current tenant's active assignments after a convergence outside the tool sync wrote grants."""
        tenant_key = get_current_tenant() or "_default"
        with self._tenant_lock:
            state = self._tenant_states.get(tenant_key)
        if state is not None:
            await state._load_tool_assignments_from_db(db)

    async def ensure_system_tools_synced_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Converge system tools on a runtime read when runtime sync is enabled."""
        if not AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
            return 0
        tenant_key = get_current_tenant() or "_default"

        with self._tenant_lock:
            if tenant_key not in self._tenant_states:
                self._tenant_states[tenant_key] = TenantToolState()
            state = self._tenant_states[tenant_key]

        return await state.ensure_system_tools_synced(db, raise_on_error=raise_on_error)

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
        code_tools = self._code_tool_snapshot()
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

    def clear(self) -> None:
        """Clear all registered tools (useful for testing)."""
        with self._lock:
            self._tools_by_name.clear()
            self._tools_by_id.clear()
            self._sub_agent_evictability.clear()
        with self._tenant_lock:
            self._tenant_states.clear()
        logger.debug("GlobalToolRegistry cleared")

    def get_stats(self) -> dict[str, Any]:
        """Get registry statistics."""
        with self._lock:
            stats = {
                "total_tools": len(self._tools_by_name),
                "tool_names": list(self._tools_by_name.keys()),
            }
        with self._tenant_lock:
            stats["tenant_states_cached"] = len(self._tenant_states)
        return stats


# Global instance
tool_registry = GlobalToolRegistry()


class GuardrailRegistry:
    """Global registry of code-declared guardrail definitions.

    ``framework.guardrails.definitions`` registers the built-ins here, mirroring
    ``system_kb`` registration for pure-config resources. Definitions are
    process-wide and identical across tenants; tenant bootstrap upserts them
    into the per-tenant ``guardrails`` catalog and seeds the ``agent_guardrails``
    junction.

    Registration is idempotent for a re-import of the same slug (a frozen
    definition compares equal to itself) and fails loudly when the same slug is
    registered with different configuration. Insertion order is preserved so
    downstream consumers see a stable, code-declared order.
    """

    def __init__(self) -> None:
        self._definitions: dict[str, GuardrailDefinition] = {}
        self._lock = threading.RLock()

    def register(self, definition: GuardrailDefinition) -> GuardrailDefinition:
        validate_guardrail_config(definition, definition.default_config)
        with self._lock:
            existing = self._definitions.get(definition.slug)
            if existing is not None and existing != definition:
                raise ValueError(
                    f"Conflicting guardrail registration for slug {definition.slug!r}: "
                    f"already registered with different configuration."
                )
            self._definitions[definition.slug] = definition
            logger.debug(f"Registered guardrail definition {definition.slug!r}")
            return definition

    def get(self, slug: str) -> GuardrailDefinition | None:
        with self._lock:
            return self._definitions.get(slug)

    def list_definitions(self) -> list[GuardrailDefinition]:
        with self._lock:
            return list(self._definitions.values())

    def slugs(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._definitions)

    def clear(self) -> None:
        """Clear all registered guardrails (test-only)."""
        with self._lock:
            self._definitions.clear()


# Global instance
guardrail_registry = GuardrailRegistry()
