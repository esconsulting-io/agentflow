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

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import threading
from typing import TYPE_CHECKING

from agentflow_core.content_sources.registry import registering_report
from agentflow_core.database.connection import require_resolved_tenant_name
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tool_catalog import registered_tools
from agentflow_core.tools.retired import RETIRED_EVICTABLE_TOOLS

logger = get_logger()

if TYPE_CHECKING:
    from agentflow_core.tools.tenant_registry import TenantToolState
    from agentflow_core.tools.tool import Tool

ToolRegistrationHook = Callable[["Tool"], None]


def _tool_implementation_key(tool: Tool) -> tuple[str, str] | None:
    """Return a stable implementation key for duplicate-registration checks."""
    func = getattr(tool, "func", None)
    if func is not None:
        return ("func", f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', '')}")
    function_code = getattr(tool, "function_code", None)
    if isinstance(function_code, str) and function_code.strip():
        return ("code", function_code.strip())
    return None


@dataclass(frozen=True)
class CodeToolSnapshot:
    """The code tools registered at one moment, as ``GlobalToolRegistry.snapshot`` copied them."""

    by_name: Mapping[str, Tool]
    by_id: Mapping[str, Tool]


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

    def _run_tool_registration_hooks(self, tool: Tool) -> None:
        with self._lock:
            hooks = tuple(self._tool_registration_hooks)

        for hook in hooks:
            hook(tool)

    def register_tool(self, tool: Tool) -> None:
        """
        Register a tool in the global registry.

        A name registered again by the same implementation (same function module and
        qualname, or the same ``function_code``) replaces the registered instance under
        both its name and its id. A name registered by a different implementation, or an
        id already held by another name, raises ``ValueError``.
        """
        with self._lock:
            tool_name = tool.name
            existing_tool = self._tools_by_name.get(tool_name)
            if existing_tool is not None:
                existing_key = _tool_implementation_key(existing_tool)
                new_key = _tool_implementation_key(tool)
                if existing_key != new_key or (existing_key is None and existing_tool.id != tool.id):
                    raise ValueError(
                        f"Conflicting tool registration for '{tool_name}'. "
                        f"Existing implementation={existing_key}, new implementation={new_key}"
                    )

            existing_by_id = self._tools_by_id.get(tool.id)
            if existing_by_id is not None and existing_by_id.name != tool_name:
                raise ValueError(
                    f"Conflicting tool ID registration for '{tool.id}'. "
                    f"Existing name={existing_by_id.name}, new name={tool_name}"
                )

            if existing_tool is not None:
                self._tools_by_id = {
                    tool_id: registered
                    for tool_id, registered in self._tools_by_id.items()
                    if registered is not existing_tool
                }
            tool.is_shared_definition = True
            self._tools_by_name[tool_name] = tool
            self._tools_by_id[tool.id] = tool
        if (report := registering_report.get()) is not None:
            report.add("tool", tool_name)
        logger.debug(f"Registered tool '{tool_name}' (ID: {tool.id})")

        self._run_tool_registration_hooks(tool)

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
        4. ``RETIRED_EVICTABLE_TOOLS``: a retired tool keeps its flag so payloads stored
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

        return tool_name in RETIRED_EVICTABLE_TOOLS

    def _code_tool_snapshot(self) -> dict[str, Tool]:
        """Return copied code-tool definitions for tenant-aware resolution."""
        with self._lock:
            return dict(self._tools_by_name)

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
                tenant_key = require_resolved_tenant_name()
                state = self._tenant_states.pop(tenant_key, None)
                if state:
                    state.invalidate()
                logger.debug(f"Invalidated tenant tool state for '{tenant_key}'")

    def list_all_tools(self) -> list[Tool]:
        """Get all registered code-based tools."""
        with self._lock:
            return list(self._tools_by_name.values())

    def snapshot(self) -> CodeToolSnapshot:
        """Return a copy of the registered code tools, by name and by ID, for ``restore``."""
        with self._lock:
            return CodeToolSnapshot(by_name=dict(self._tools_by_name), by_id=dict(self._tools_by_id))

    def restore(self, snapshot: CodeToolSnapshot) -> None:
        """Make the registered code tools exactly those in ``snapshot``, dropping any registered since."""
        with self._lock:
            self._tools_by_name = dict(snapshot.by_name)
            self._tools_by_id = dict(snapshot.by_id)

    def clear(self) -> None:
        """Clear all registered tools (useful for testing)."""
        with self._lock:
            self._tools_by_name.clear()
            self._tools_by_id.clear()
            self._sub_agent_evictability.clear()
        with self._tenant_lock:
            self._tenant_states.clear()
        logger.debug("GlobalToolRegistry cleared")


# Global instance
tool_registry = GlobalToolRegistry()
registered_tools.set(tool_registry)
