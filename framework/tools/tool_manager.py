# agent-server/framework/tools/tool_manager.py

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Executable

if TYPE_CHECKING:
    from framework.models.approval_models import ApprovalConfig

logger = get_logger()


class ToolManager:
    """Manages the registration and retrieval of tools (and sub-agents) for an agent.

    Sub-agents are stored here as first-class entries alongside tools. The
    distinguishing discriminator is ``entry.role`` (``ExecutionType.TOOL`` vs
    ``ExecutionType.SUB_AGENT``); callers that need to dispatch differently
    (e.g. ``ToolExecutor``) branch on that role instead of maintaining a
    parallel ``sub_agents`` dict.
    """

    def __init__(self, agent_name: str):
        """
        Initializes the ToolManager.

        Args:
            agent_name: The name of the agent this manager belongs to (for logging).
        """
        self._tools_by_id: dict[str, Executable] = {}
        self._tools_by_name: dict[str, Executable] = {}
        self.agent_name = agent_name
        self.logger = logger
        # Cached OpenAI tool definitions — invalidated on register/remove.
        self._tools_cache: list[dict[str, Any]] | None = None
        # Per-agent approval overrides from agent_tools.config.
        # Keyed by tool name. None value = explicitly disabled (override tool default to OFF).
        self._approval_overrides: dict[str, ApprovalConfig | None] = {}

    def set_approval_override(self, tool_name: str, config: ApprovalConfig | None) -> None:
        """Set a per-agent approval override for a tool."""
        self._approval_overrides[tool_name] = config

    def has_approval_override(self, tool_name: str) -> bool:
        """Check if a per-agent approval override exists for a tool."""
        return tool_name in self._approval_overrides

    def get_approval_override(self, tool_name: str) -> ApprovalConfig | None:
        """Get the per-agent approval override for a tool.

        Returns ApprovalConfig when approval is enabled, or None when
        explicitly disabled. Raises KeyError if no override exists —
        call has_approval_override first.
        """
        return self._approval_overrides[tool_name]

    def get_effective_approval_config(self, tool_name: str) -> ApprovalConfig | None:
        """Get the approval config for a tool, checking per-agent overrides first.

        Returns the per-agent override if set, otherwise falls back to the
        tool's own approval_config (decorator default). Sub-agents do not
        carry an approval_config attribute and return ``None``.
        """
        if tool_name in self._approval_overrides:
            return self._approval_overrides[tool_name]
        entry = self._tools_by_name.get(tool_name)
        if entry is None:
            return None
        return getattr(entry, "approval_config", None)

    def _tool_to_api_dict(self, tool: Executable, *, include_role: bool) -> dict[str, Any]:
        # Deepcopy the cached schema before exposing it to API consumers so a
        # downstream mutation of ``parameters`` cannot corrupt the tool's
        # cached ``_openai_parameters_schema`` (shared via ``_tool_definition``
        # and ``self._tools_cache``).
        raw_parameters = getattr(tool, "input_schema_openai", None) or {}
        result: dict[str, Any] = {
            "id": getattr(tool, "id", None),
            "name": tool.name,
            "label": tool.label,
            "description": tool.description or "",
            "parameters": copy.deepcopy(raw_parameters),
            "group": getattr(tool, "group", None),
            # SubAgent now initializes ``self.tags = []`` at __init__, so a
            # future refactor that misses that guarantee would be the only
            # way tags could be None here. ``or []`` keeps this defense in
            # depth — missing attr *or* None both resolve to [].
            "tags": getattr(tool, "tags", None) or [],
            "icon": tool.icon,
            "icon_variant": tool.icon_variant,
            "icon_color": tool.icon_color,
            "animation_type": tool.animation_type,
        }
        if include_role:
            result["role"] = tool.role.value
        return result

    def register_tool(self, tool_instance: Executable):
        """
        Registers a pre-instantiated tool or sub-agent for the agent.

        Accepts any ``Executable`` that exposes the tool-protocol surface
        (``id``, ``name``, ``description``, ``role``, ``get_tool_definition``,
        ``input_schema_openai``, ``run``). Both ``Tool`` and ``SubAgent``
        satisfy this; registering a sub-agent here replaces the legacy
        fake-Tool wrapper pattern.

        Uniqueness check should be performed by the caller (e.g., BaseAgent).
        """
        if not isinstance(tool_instance, Executable):
            raise TypeError(f"Expected an Executable (Tool or SubAgent) instance, got {type(tool_instance)}")

        tool_name = tool_instance.name
        tool_id = getattr(tool_instance, "id", None)
        if not tool_id:
            raise ValueError(f"Executable '{tool_name}' must expose a non-empty 'id' attribute")

        existing = self._tools_by_name.get(tool_name)
        if existing is not None and getattr(existing, "id", None) != tool_id:
            raise ValueError(
                f"Duplicate tool name '{tool_name}' for agent '{self.agent_name}'. "
                f"Existing ID: {getattr(existing, 'id', None)}, new ID: {tool_id}"
            )
        existing_by_id = self._tools_by_id.get(tool_id)
        if existing_by_id is not None and existing_by_id.name != tool_name:
            raise ValueError(
                f"Duplicate tool ID '{tool_id}' for agent '{self.agent_name}'. "
                f"Existing name: {existing_by_id.name}, new name: {tool_name}"
            )

        # Invalidate cached definitions only after validation succeeds.
        self._tools_cache = None

        # Store by ID (primary storage) and name (secondary index).
        self._tools_by_id[tool_id] = tool_instance
        self._tools_by_name[tool_name] = tool_instance

        # Only log at debug level - batch summary logged elsewhere
        self.logger.debug(
            f"Registered '{tool_name}' (ID: {tool_id}, Role: {tool_instance.role}) "
            f"for agent '{self.agent_name}'. Total: {len(self._tools_by_id)}",
            agent=self.agent_name,
            tool=tool_name,
        )

    def list_tools(self, format: str = "openai") -> list[Any]:
        """List available tools in the specified format.

        When ``format == "openai"`` and no filter is applied, returns the
        cached tool-definition list to avoid rebuilding per request.
        """
        if format == "openai":
            return self.get_openai_tools()
        return self._format_tools(list(self._tools_by_id.values()), format=format)

    async def list_agents(self, format: str = "internal", agent_registry: Any | None = None) -> list[Any]:
        """
        Lists available sub-agents from the provided agent registry.

        This method intentionally does not import the FastAPI app layer. Callers that need
        sub-agent listings should pass an agent registry instance (e.g., from the app layer).
        """
        if agent_registry is None:
            sub_agents: list[Any] = []
        else:
            try:
                agent_configs = await agent_registry.list_active_agents()
                loaded_agents = await asyncio.gather(
                    *(agent_registry.get_agent_by_id(cfg.id, use_cache=True) for cfg in agent_configs),
                    return_exceptions=True,
                )
                sub_agents = [
                    agent
                    for agent in loaded_agents
                    if not isinstance(agent, Exception)
                    and agent is not None
                    and getattr(agent, "name", None) != self.agent_name
                ]
            except (ValueError, TypeError, RuntimeError) as e:
                logger.warning(f"Failed to load sub-agent list for '{self.agent_name}': {e}", exc_info=True)
                sub_agents = []

        if format == "internal":
            return [
                {
                    "name": agent.name,
                    "description": getattr(agent, "description", None),
                    "icon": getattr(agent, "icon", None),
                    "tool_count": len(agent.tool_manager.list_tools()),
                }
                for agent in sub_agents
            ]
        elif format == "names":
            return [agent.name for agent in sub_agents]
        else:
            raise ValueError(f"Unsupported format for list_agents: {format}")

    def get_tool(self, tool_name: str) -> Executable | None:
        """Retrieves a registered tool or sub-agent by name."""
        return self._tools_by_name.get(tool_name)

    def get_tool_by_id(self, tool_id: str) -> Executable | None:
        """Retrieves a registered tool or sub-agent by ID."""
        return self._tools_by_id.get(tool_id)

    def has_tool_id(self, tool_id: str) -> bool:
        """Check if a tool with the given ID is already registered."""
        return self.get_tool_by_id(tool_id) is not None

    def iter_sub_agents(self) -> list[Executable]:
        """Return registered entries whose role is ``SUB_AGENT``.

        Used by ``Agent`` to project a sub-agent view over the unified
        registry without keeping a parallel dict.
        """
        return [entry for entry in self._tools_by_id.values() if entry.role == ExecutionType.SUB_AGENT]

    @staticmethod
    def _sorted_tool_list(tools: list[Executable]) -> list[Executable]:
        """Return a deterministic order for LLM-facing definitions."""
        return sorted(tools, key=lambda tool: (tool.name, getattr(tool, "id", "")))

    @staticmethod
    def _tool_definition_for_cache(tool: Executable) -> dict[str, Any]:
        """Return the tool's canonical definition; callers deepcopy before exposing it."""
        definition = getattr(tool, "_tool_definition", None)
        if isinstance(definition, dict):
            return definition
        return tool.get_tool_definition()

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Returns the list of tools formatted for OpenAI API (cached)."""
        if self._tools_cache is not None:
            return copy.deepcopy(self._tools_cache)
        logger.debug(f"get_openai_tools called for '{self.agent_name}': {len(self._tools_by_id)} tools available")
        self._tools_cache = [
            self._tool_definition_for_cache(tool) for tool in self._sorted_tool_list(list(self._tools_by_id.values()))
        ]
        return copy.deepcopy(self._tools_cache)

    def get_filtered_tools(self, tool_filter: list[str] | None = None, format: str = "openai") -> list[Any]:
        """
        Get tools filtered by provided tool names/IDs.

        Args:
            tool_filter: List of tool names or IDs to include. If None, returns all tools.
            format: Format to return tools in ("openai", "internal", "api", "names", "objects")

        Returns:
            List of filtered tools in the specified format
        """
        if tool_filter is None:
            return self.list_tools(format=format)

        filter_set = set(tool_filter)
        filtered_tools = [
            tool
            for tool in self._tools_by_id.values()
            if tool.name in filter_set or getattr(tool, "id", None) in filter_set
        ]

        if tool_filter:
            self.logger.debug(
                f"Filtered tools for agent '{self.agent_name}': "
                f"{len(filtered_tools)}/{len(self._tools_by_id)} tools selected",
                agent=self.agent_name,
                tool_filter=tool_filter,
                selected_count=len(filtered_tools),
                total_count=len(self._tools_by_id),
            )

        return self._format_tools(filtered_tools, format=format)

    def _format_tools(self, tools: list[Executable], *, format: str) -> list[Any]:
        """Shared formatter used by list_tools and get_filtered_tools.

        The uncached OpenAI path (filtered results) builds fresh definitions on
        every call; the unfiltered cached path lives in ``get_openai_tools``.
        """
        if format == "openai":
            return [tool.get_tool_definition() for tool in self._sorted_tool_list(tools)]
        if format == "internal":
            return [
                {
                    "id": getattr(tool, "id", None),
                    "name": tool.name,
                    "label": tool.label,
                    "description": tool.description,
                    # Deepcopy the cached schema; see ``_tool_to_api_dict``.
                    "input_schema_openai": copy.deepcopy(getattr(tool, "input_schema_openai", None)),
                    "callable_type": tool.role,
                    # Defense in depth — see _tool_to_api_dict for rationale.
                    "tags": getattr(tool, "tags", None) or [],
                    "group": getattr(tool, "group", None),
                    "icon": tool.icon,
                }
                for tool in tools
            ]
        if format == "api":
            return [self._tool_to_api_dict(tool, include_role=True) for tool in tools]
        if format == "names":
            return [tool.name for tool in tools]
        if format == "objects":
            return list(tools)
        raise ValueError(f"Unsupported format for tools: {format}")

    def get_filtered_tool_definitions(self, tool_filter: list[str] | None = None) -> list[dict[str, Any]]:
        """
        Get filtered tool definitions for LLM function calling.

        Args:
            tool_filter: List of tool names or IDs to include. If None, returns all tools.

        Returns:
            List of filtered tool definitions in OpenAI function calling format
        """
        return self.get_filtered_tools(tool_filter=tool_filter, format="openai")

    def remove_tool(self, tool_name: str) -> bool:
        """
        Removes a registered tool instance by name.

        Args:
            tool_name: The name of the tool to remove

        Returns:
            True if tool was removed, False if tool was not found
        """
        if tool_name not in self._tools_by_name:
            return False

        removed_tool = self._tools_by_name.pop(tool_name)
        removed_id = getattr(removed_tool, "id", None)
        if removed_id:
            self._tools_by_id.pop(removed_id, None)
        self._approval_overrides.pop(tool_name, None)
        self._tools_cache = None
        self.logger.debug(
            f"Tool '{tool_name}' removed from agent '{self.agent_name}'",
            agent=self.agent_name,
            tool=tool_name,
        )
        return True

    @property
    def tools(self) -> dict[str, Executable]:
        """Returns the dictionary of registered tools (and sub-agents) keyed by name."""
        return self._tools_by_name
