"""
Framework Registry

This module provides centralized registration for tools.
It maintains shared instances to prevent duplication and provides capability control.

Tool state is split into two layers:
1. GlobalToolRegistry — holds code-based tool instances (from @tool decorators).
   These are identical across all tenants.
2. TenantToolState — holds per-tenant tool-agent assignments and user-created tools.
   Loaded lazily from the tenant's database on first access.

Decorators (@tool) are the source of truth for system tools. On first tenant
access, TenantToolState auto-syncs tool metadata and agent assignments to the
DB (tools + agent_tools tables) so the DB stays in sync with code without
a separate tool-seeding implementation.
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
from framework.tools.integration_dependencies import integration_dependencies_to_dicts
from framework.tools.tool import TOOL_RUNTIME_VISIBILITY_ALWAYS, TOOL_RUNTIME_VISIBILITY_VALUES, Tool

logger = get_logger()

ToolRegistrationHook = Callable[[Tool], None]


def _tool_runtime_visibility(tool: Tool) -> str:
    visibility = getattr(tool, "runtime_visibility", TOOL_RUNTIME_VISIBILITY_ALWAYS)
    if not isinstance(visibility, str) or visibility not in TOOL_RUNTIME_VISIBILITY_VALUES:
        return TOOL_RUNTIME_VISIBILITY_ALWAYS
    return visibility


def _is_runtime_visible_tool(tool: Tool) -> bool:
    return _tool_runtime_visibility(tool) != TOOL_RUNTIME_VISIBILITY_ALWAYS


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
    - tenant_disabled_assignments: inactive tenant DB assignment rows
    - user_tools: user-created tools stored in the tenant's DB
    """

    def __init__(self):
        self._tenant_active_assignments: dict[str, set[str]] = defaultdict(set)  # tool_name -> {agent_names}
        self._tenant_disabled_assignments: dict[str, set[str]] = defaultdict(set)  # tool_name -> {agent_names}
        self._active_system_tool_names: set[str] | None = None
        self._user_tools: dict[str, Tool] = {}  # tool_name -> Tool
        self._loaded: bool = False
        self._load_lock = asyncio.Lock()

    async def _load_tool_assignments_from_db(self, db: Any) -> int:
        """Load tool-agent assignments from the tenant DB into memory.

        Loads both active and inactive rows so that explicitly-disabled
        assignments can be distinguished from unassigned tools at lookup
        time. Inactive rows go into ``_tenant_disabled_assignments``.
        """
        from sqlalchemy import text

        async with db.async_session_factory() as session:
            system_tool_rows = await session.execute(
                text("SELECT name FROM tools WHERE is_system_tool = true AND is_active = true")
            )
            assignment_rows = await session.execute(
                text("""
                    SELECT at.tool_name, at.is_active, a.name as agent_name
                    FROM agent_tools at
                    JOIN agents a ON at.agent_id = a.id
                    LEFT JOIN tools t ON t.name = at.tool_name
                    WHERE a.is_active = true
                      AND (t.name IS NULL OR t.is_active = true)
                """)
            )
            active_system_tool_names = {row.name for row in system_tool_rows.fetchall()}
            assignments = assignment_rows.fetchall()

        self._active_system_tool_names = active_system_tool_names
        self._tenant_active_assignments.clear()
        self._tenant_disabled_assignments.clear()
        for row in assignments:
            if row.is_active:
                self._tenant_active_assignments[row.tool_name].add(row.agent_name)
            else:
                self._tenant_disabled_assignments[row.tool_name].add(row.agent_name)

        return len(assignments)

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

            await self.sync_decorator_targets_to_db(db, raise_on_error=True)
            if self._active_system_tool_names is None:
                try:
                    assignment_count = await self._load_tool_assignments_from_db(db)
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
        """Explicitly sync decorator-defined system tools into this tenant DB."""
        return await self._sync_decorator_targets_to_db(db, raise_on_error=raise_on_error)

    async def _sync_decorator_targets_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """
        Sync code-based tool definitions and agent assignments to the DB.

        Decorators (@tool) are the source of truth for system tools. This:
        1. Inserts new system tools and updates system-owned fields
           (description, configuration) on existing system tools.
           User-created tools with the same name are never overwritten.
        2. Upserts tool-agent assignments into the agent_tools table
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

        if not all_tools:
            return 0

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
                    if targets or tool_name in all_targets or role_targets:
                        expanded_targets[tool_name] = targets

                # --- Upsert tool metadata ---
                tools_synced = 0
                for tool_name, tool in all_tools.items():
                    target_agents = sorted(expanded_targets.get(tool_name, set()))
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
                        "target_agents": target_agents,
                    }
                    config = json.dumps(config_payload, default=str)
                    result = await session.execute(
                        text("""
                            INSERT INTO tools (id, name, description, configuration, is_system_tool, is_active)
                            VALUES (gen_random_uuid(), :name, :description, CAST(:config AS jsonb), true, true)
                            ON CONFLICT (name) DO UPDATE SET
                                description = EXCLUDED.description,
                                configuration = EXCLUDED.configuration
                                    || CASE
                                        WHEN tools.configuration ? 'require_approval'
                                        THEN jsonb_build_object(
                                            'require_approval',
                                            tools.configuration->'require_approval'
                                        )
                                        ELSE '{}'::jsonb
                                    END
                                    || CASE
                                        WHEN tools.configuration ? 'approval_timeout'
                                        THEN jsonb_build_object(
                                            'approval_timeout',
                                            tools.configuration->'approval_timeout'
                                        )
                                        ELSE '{}'::jsonb
                                    END,
                                is_active = CASE
                                    WHEN :runtime_visible_tool
                                    THEN true
                                    WHEN tools.configuration->>'disabled_reason' = 'removed_from_code'
                                    THEN true
                                    ELSE tools.is_active
                                END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE tools.is_system_tool = true
                        """),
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
                        SELECT name FROM tools
                        WHERE is_system_tool = true
                          AND is_active = true
                          AND name = ANY(:active_names)
                    """),
                    {"active_names": list(active_tool_names)},
                )
                active_system_tool_names = {row.name for row in system_tool_rows.fetchall()}

                # --- Upsert agent_tools assignments ---
                assignments_synced = 0
                for tool_name, agent_names in expanded_targets.items():
                    if tool_name not in active_system_tool_names:
                        continue
                    for agent_name in agent_names:
                        agent_id = agent_name_to_id.get(agent_name)
                        if not agent_id:
                            continue
                        result = await session.execute(
                            text("""
                                INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                                VALUES (:agent_id, :tool_name, '{}'::jsonb, true)
                                ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                                    config = CASE
                                        WHEN :runtime_visible_tool
                                        THEN agent_tools.config - 'disabled_reason'
                                        WHEN agent_tools.config->>'disabled_reason'
                                            IN ('moved_from_decorator_target', 'removed_from_code')
                                        THEN agent_tools.config - 'disabled_reason'
                                        ELSE agent_tools.config
                                    END,
                                    is_active = CASE
                                        WHEN :runtime_visible_tool
                                        THEN true
                                        WHEN agent_tools.config->>'disabled_reason'
                                            IN ('moved_from_decorator_target', 'removed_from_code')
                                        THEN true
                                        ELSE agent_tools.is_active
                                    END,
                                    updated_at = CASE
                                        WHEN :runtime_visible_tool
                                        THEN CURRENT_TIMESTAMP
                                        WHEN agent_tools.config->>'disabled_reason'
                                            IN ('moved_from_decorator_target', 'removed_from_code')
                                        THEN CURRENT_TIMESTAMP
                                        ELSE agent_tools.updated_at
                                    END
                            """),
                            {
                                "agent_id": agent_id,
                                "tool_name": tool_name,
                                "runtime_visible_tool": _is_runtime_visible_tool(all_tools[tool_name]),
                            },
                        )
                        assignments_synced += result.rowcount or 0

                global_assignments_reactivated = 0
                global_tool_names = sorted(
                    tool_name
                    for tool_name in active_system_tool_names
                    if not all_targets.get(tool_name) and not all_role_targets.get(tool_name)
                )
                # Only restore rows the sync job disabled for truly unscoped system tools.
                # Manual/admin disables use other reason codes and stay inactive.
                if global_tool_names:
                    result = await session.execute(
                        text("""
                            UPDATE agent_tools
                            SET is_active = true,
                                updated_at = CURRENT_TIMESTAMP,
                                config = COALESCE(config, '{}'::jsonb) - 'disabled_reason'
                            WHERE is_active = false
                              AND tool_name = ANY(:tool_names)
                              AND tool_name IN (
                                SELECT name FROM tools
                                WHERE is_system_tool = true AND is_active = true
                              )
                              AND agent_id IN (
                                SELECT id FROM agents WHERE is_active = true
                              )
                              AND COALESCE(config, '{}'::jsonb)->>'disabled_reason'
                                  IN ('moved_from_decorator_target', 'removed_from_code')
                        """),
                        {"tool_names": global_tool_names},
                    )
                    global_assignments_reactivated = result.rowcount or 0

                # --- Prune stale agent assignments for tools that moved between agents ---
                # If a tool's decorator targets changed, deactivate DB rows for agents
                # that are no longer declared targets.
                reassignments_pruned = 0
                for tool_name in active_system_tool_names:
                    if tool_name not in expanded_targets:
                        continue
                    agent_names = expanded_targets[tool_name]
                    valid_agent_ids = [agent_name_to_id[a] for a in agent_names if a in agent_name_to_id]
                    if valid_agent_ids:
                        result = await session.execute(
                            text("""
                                UPDATE agent_tools
                                SET is_active = false,
                                    updated_at = CURRENT_TIMESTAMP,
                                    config = jsonb_set(
                                        COALESCE(config, '{}'::jsonb),
                                        '{disabled_reason}',
                                        '"moved_from_decorator_target"'::jsonb,
                                        true
                                    )
                                WHERE tool_name = :tool_name AND is_active = true
                                  AND agent_id::text NOT IN (
                                    SELECT unnest(CAST(:valid_ids AS text[]))
                                  )
                                  AND agent_id IN (
                                    SELECT a.id FROM agents a
                                    JOIN tools t ON t.name = :tool_name AND t.is_system_tool = true
                                    WHERE a.is_active = true
                                  )
                            """),
                            {"tool_name": tool_name, "valid_ids": valid_agent_ids},
                        )
                        reassignments_pruned += result.rowcount or 0
                    else:
                        result = await session.execute(
                            text("""
                                UPDATE agent_tools
                                SET is_active = false,
                                    updated_at = CURRENT_TIMESTAMP,
                                    config = jsonb_set(
                                        COALESCE(config, '{}'::jsonb),
                                        '{disabled_reason}',
                                        '"moved_from_decorator_target"'::jsonb,
                                        true
                                    )
                                WHERE tool_name = :tool_name AND is_active = true
                                  AND tool_name IN (
                                    SELECT name FROM tools WHERE name = :tool_name AND is_system_tool = true
                                  )
                            """),
                            {"tool_name": tool_name},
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
                            UPDATE agent_tools
                            SET is_active = false,
                                updated_at = CURRENT_TIMESTAMP,
                                config = jsonb_set(
                                    COALESCE(config, '{}'::jsonb),
                                    '{disabled_reason}',
                                    '"removed_from_code"'::jsonb,
                                    true
                                )
                            WHERE is_active = true AND tool_name = ANY(:stale_names)
                        """),
                        {"stale_names": stale_names},
                    )
                    assignments_pruned = result.rowcount or 0

                await session.commit()

            await self._load_tool_assignments_from_db(db)
            sync_count = (
                tools_synced
                + assignments_synced
                + global_assignments_reactivated
                + tools_pruned
                + assignments_pruned
                + reassignments_pruned
            )

            parts = []
            if tools_synced:
                parts.append(f"{tools_synced} tool definitions")
            if assignments_synced:
                parts.append(f"{assignments_synced} agent assignments")
            if global_assignments_reactivated:
                parts.append(f"{global_assignments_reactivated} global assignments reactivated")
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
        agent_role: Any = None,
        code_tools: Mapping[str, Tool],
        decorator_targets_by_tool: Mapping[str, AbstractSet[str]],
        decorator_role_targets_by_tool: Mapping[str, AbstractSet[str]] | None = None,
    ) -> list[Tool]:
        """
        Return code tools filtered by decorator scope plus tenant disables, and user tools by tenant assignment.

        Args:
            agent_name: Name of the agent to get tools for
            code_tools: Code-defined tools from GlobalToolRegistry.
            decorator_targets_by_tool: Decorator-declared tool targets from GlobalToolRegistry.

        Returns:
            List of Tool instances available to this agent for this tenant
        """
        available_tools = []
        decorator_role_targets_by_tool = decorator_role_targets_by_tool or {}

        # Add code tools based on decorator scope plus tenant activity/disabled rows.
        for tool_name, tool in code_tools.items():
            runtime_visible_tool = _is_runtime_visible_tool(tool)
            if (
                self._active_system_tool_names is not None
                and tool_name not in self._active_system_tool_names
                and not runtime_visible_tool
            ):
                continue
            if agent_name in self._tenant_disabled_assignments.get(tool_name, set()) and not runtime_visible_tool:
                continue
            decorator_targets = decorator_targets_by_tool.get(tool_name)
            decorator_role_targets = decorator_role_targets_by_tool.get(tool_name)
            if _tool_targets_agent(
                agent_name=agent_name,
                agent_role=agent_role,
                target_agents=decorator_targets,
                target_roles=decorator_role_targets,
            ):
                available_tools.append(tool)

        # Add user-created tools only when actively assigned to this agent.
        for tool_name, tool in self._user_tools.items():
            if agent_name in self._tenant_disabled_assignments.get(tool_name, set()):
                continue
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
        self._tenant_active_assignments.clear()
        self._tenant_disabled_assignments.clear()
        self._active_system_tool_names = None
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
        """Return copied code-tool state for tenant-aware resolution."""
        with self._lock:
            return (
                dict(self._tools_by_name),
                {name: set(targets) for name, targets in self._decorator_declared_targets.items()},
                {name: set(targets) for name, targets in self._decorator_declared_role_targets.items()},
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

    async def get_effective_tools_for_agent(self, agent_name: str, *, agent_role: Any = None) -> list[Tool]:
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
        code_tools, decorator_targets_by_tool, decorator_role_targets_by_tool = self._code_tool_snapshot()
        tools = tenant_state._resolve_effective_tools_for_agent(
            agent_name,
            agent_role=agent_role,
            code_tools=code_tools,
            decorator_targets_by_tool=decorator_targets_by_tool,
            decorator_role_targets_by_tool=decorator_role_targets_by_tool,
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

    async def list_all_tools_scoped(self) -> list[Tool]:
        """Get all tools including tenant's user-created tools."""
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

    async def load_from_database(self) -> int:
        """
        Load tool-agent assignments from the database (agent_tools table)
        into the current tenant's TenantToolState.

        This is now a convenience wrapper around get_tenant_state().ensure_loaded().
        The actual loading happens lazily per-tenant.

        Returns:
            Number of tool-agent assignments loaded
        """
        tenant_state = await self.get_tenant_state()
        return tenant_state.active_tool_assignment_count()


# Global instance
tool_registry = GlobalToolRegistry()
