# agent-server/framework/tools/tool_manager.py

from __future__ import annotations

import asyncio
from typing import Any

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger

# Framework imports
from framework.tools.tool import Tool

logger = get_logger()


class ToolManager:
    """Manages the registration and retrieval of tools for an agent."""

    def __init__(self, agent_name: str):
        """
        Initializes the ToolManager.

        Args:
            agent_name: The name of the agent this manager belongs to (for logging).
        """
        self._tools_by_id: dict[str, Tool] = {}
        self._tools_by_name: dict[str, Tool] = {}
        self.agent_name = agent_name
        self.logger = logger
        # Cached OpenAI tool definitions — invalidated on register/remove.
        self._tools_cache: list[dict[str, Any]] | None = None

    def _tool_to_api_dict(self, tool: Tool, *, include_role: bool) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": tool.id,
            "name": tool.name,
            "label": getattr(tool, "label", None),
            "description": tool.description or "",
            "parameters": tool.input_schema_openai or {},
            "group": tool.group,
            "tags": tool.tags or [],
            "icon": tool.icon,
            "icon_variant": getattr(tool, "icon_variant", None),
            "icon_color": getattr(tool, "icon_color", None),
            "animation_type": getattr(tool, "animation_type", None),
        }
        if include_role:
            result["role"] = tool.role.value if hasattr(tool.role, "value") else str(tool.role)
        return result

    def register_tool(self, tool_instance: Tool):
        """
        Registers a pre-instantiated Tool instance for the agent.
        Uniqueness check should be performed by the caller (e.g., BaseAgent).
        """
        if not isinstance(tool_instance, Tool):
            raise TypeError(f"Expected a Tool instance, got {type(tool_instance)}")

        tool_name = tool_instance.name
        tool_id = tool_instance.id

        # Invalidate cached definitions.
        self._tools_cache = None

        # Store by ID (primary storage)
        self._tools_by_id[tool_id] = tool_instance

        # Store by name (secondary index). Do not allow silent overwrites.
        existing = self._tools_by_name.get(tool_name)
        if existing is not None and existing.id != tool_id:
            raise ValueError(
                f"Duplicate tool name '{tool_name}' for agent '{self.agent_name}'. "
                f"Existing ID: {existing.id}, new ID: {tool_id}"
            )
        self._tools_by_name[tool_name] = tool_instance

        # Only log at debug level - batch summary logged elsewhere
        self.logger.debug(
            f"Registered tool '{tool_name}' (ID: {tool_id}, Role: {tool_instance.role}) for agent '{self.agent_name}'. Total: {len(self._tools_by_id)}",
            agent=self.agent_name,
            tool=tool_name,
        )

    def list_tools(self, format: str = "openai") -> list[Any]:
        """Lists available tools in the specified format."""
        if format == "openai":
            return self.get_openai_tools()
        elif format == "internal":
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
                    "label": getattr(tool, "label", None),
                    "description": tool.description,
                    "input_schema_openai": tool.input_schema_openai,
                    "callable_type": tool.role,
                    "tags": tool.tags,
                    "group": tool.group,
                    "icon": tool.icon,
                }
                for tool in self._tools_by_id.values()
            ]
        elif format == "api":
            return [self._tool_to_api_dict(tool, include_role=True) for tool in self._tools_by_id.values()]
        elif format == "names":
            return list(self._tools_by_name.keys())
        elif format == "objects":
            return list(self._tools_by_id.values())
        else:
            raise ValueError(f"Unsupported format for list_tools: {format}")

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
                    *(agent_registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
                    return_exceptions=True,
                )
                sub_agents = [
                    agent
                    for agent in loaded_agents
                    if not isinstance(agent, Exception)
                    and agent is not None
                    and getattr(agent, "name", None) != self.agent_name
                ]
            except Exception as e:
                logger.warning("Failed to load sub-agent list for '%s': %s", self.agent_name, e, exc_info=True)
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

    def get_tool(self, tool_name: str) -> Tool | None:
        """Retrieves a registered tool instance by name."""
        return self._tools_by_name.get(tool_name)

    def get_tool_by_id(self, tool_id: str) -> Tool | None:
        """Retrieves a registered tool instance by ID."""
        return self._tools_by_id.get(tool_id)

    def has_tool_id(self, tool_id: str) -> bool:
        """Check if a tool with the given ID is already registered."""
        return self.get_tool_by_id(tool_id) is not None

    @staticmethod
    def _sorted_tool_list(tools: list[Tool]) -> list[Tool]:
        """Return a deterministic tool order for LLM-facing definitions."""
        return sorted(tools, key=lambda tool: (tool.name, tool.id))

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Returns the list of tools formatted for OpenAI API (cached)."""
        if self._tools_cache is not None:
            return self._tools_cache
        logger.debug(f"get_openai_tools called for '{self.agent_name}': {len(self._tools_by_id)} tools available")
        self._tools_cache = [
            tool.get_tool_definition() for tool in self._sorted_tool_list(list(self._tools_by_id.values()))
        ]
        return self._tools_cache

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

        # Filter tools by both name and ID for flexibility
        filtered_tools = []
        tool_filter_set = set(tool_filter)  # Convert to set for O(1) lookup

        for tool in self._tools_by_id.values():
            if tool.name in tool_filter_set or tool.id in tool_filter_set:
                filtered_tools.append(tool)

        # Log filtering results for debugging
        if tool_filter:
            total_tools = len(self._tools_by_id)
            filtered_count = len(filtered_tools)
            self.logger.debug(
                f"Filtered tools for agent '{self.agent_name}': {filtered_count}/{total_tools} tools selected",
                agent=self.agent_name,
                tool_filter=tool_filter,
                selected_count=filtered_count,
                total_count=total_tools,
            )

        # Format the filtered results
        if format == "openai":
            return [tool.get_tool_definition() for tool in self._sorted_tool_list(filtered_tools)]
        elif format == "internal":
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
                    "label": getattr(tool, "label", None),
                    "description": tool.description,
                    "input_schema_openai": tool.input_schema_openai,
                    "callable_type": tool.role,
                    "tags": tool.tags,
                    "group": tool.group,
                    "icon": tool.icon,
                }
                for tool in filtered_tools
            ]
        elif format == "api":
            # Preserve existing external behavior: this path historically omitted `role`.
            return [self._tool_to_api_dict(tool, include_role=False) for tool in filtered_tools]
        elif format == "names":
            return [tool.name for tool in filtered_tools]
        elif format == "objects":
            return filtered_tools
        else:
            raise ValueError(f"Unsupported format for get_filtered_tools: {format}")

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

        Raises:
            ToolError: If tool removal fails for any reason
        """
        try:
            if tool_name in self._tools_by_name:
                removed_tool = self._tools_by_name.pop(tool_name)
                # Also remove from ID-based storage
                self._tools_by_id.pop(removed_tool.id, None)
                self._tools_cache = None
                self.logger.debug(
                    f"Tool '{tool_name}' removed from agent '{self.agent_name}'",
                    agent=self.agent_name,
                    tool=tool_name,
                )
                return True
            else:
                raise ToolError(
                    tool_name="tool_manager",
                    message=f"Tool '{tool_name}' not found in agent '{self.agent_name}'",
                    error_type="TOOL_NOT_FOUND",
                    inputs={"tool_name": tool_name, "agent_name": self.agent_name},
                )
        except Exception as e:
            if isinstance(e, ToolError):
                raise
            raise ToolError(
                tool_name="tool_manager",
                message=f"Failed to remove tool '{tool_name}': {str(e)}",
                error_type="EXECUTION_ERROR",
                inputs={"tool_name": tool_name, "agent_name": self.agent_name},
            ) from e

    @property
    def tools(self) -> dict[str, Tool]:
        """Returns the dictionary of registered tools keyed by name."""
        return self._tools_by_name
