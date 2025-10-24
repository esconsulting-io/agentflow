# agent-server/framework/tools/tool_manager.py

from __future__ import annotations

from typing import Any

from config.error_handling import ToolError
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
        self._tools_by_id: dict[str, Tool] = {}  # Primary storage by ID
        self._tools_by_name: dict[str, Tool] = {}  # Secondary index by name for backward compatibility
        self.agent_name = agent_name
        self.logger = logger

    def register_tool(self, tool_instance: Tool):
        """
        Registers a pre-instantiated Tool instance for the agent.
        Uniqueness check should be performed by the caller (e.g., BaseAgent).
        """
        if not isinstance(tool_instance, Tool):
            raise TypeError(f"Expected a Tool instance, got {type(tool_instance)}")

        tool_name = tool_instance.name
        tool_id = tool_instance.id

        try:
            # Store by ID (primary storage)
            self._tools_by_id[tool_id] = tool_instance

            # Store by name (secondary index - may overwrite if same name)
            # This maintains backward compatibility for name-based lookups
            self._tools_by_name[tool_name] = tool_instance

            logger.info(
                f"✅ Registered tool '{tool_name}' for agent '{self.agent_name}'. Total tools now: {len(self._tools_by_id)}"
            )
            self.logger.debug(
                f"Tool '{tool_name}' (ID: {tool_id}, Role: {tool_instance.role}) registered with agent '{self.agent_name}'. Schema: {tool_instance.args_schema.__name__ if tool_instance.args_schema else 'None'}",
                agent=self.agent_name,
                tool=tool_name,
            )
        except Exception as e:
            self.logger.error(
                f"Failed to register tool '{tool_name}' with agent '{self.agent_name}': {e}",
                exc_info=True,
                agent=self.agent_name,
                tool=tool_name,
            )
            # Don't re-raise storage errors - just log them for safer registration

    def list_tools(self, format: str = "openai") -> list[Any]:
        """Lists available tools in the specified format."""
        if format == "openai":
            return self.get_openai_tools()
        elif format == "internal":
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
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
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.input_schema_openai or {},
                    "group": tool.group,
                    "tags": tool.tags or [],
                    "icon": tool.icon,
                    "icon_variant": getattr(tool, "icon_variant", None),
                    "icon_color": getattr(tool, "icon_color", None),
                    "animation_type": getattr(tool, "animation_type", None),
                    "examples": getattr(tool, "examples", []),
                    "role": tool.role.value if hasattr(tool.role, "value") else str(tool.role),
                }
                for tool in self._tools_by_id.values()
            ]
        elif format == "names":
            return list(self._tools_by_name.keys())
        elif format == "objects":
            return list(self._tools_by_id.values())
        else:
            raise ValueError(f"Unsupported format for list_tools: {format}")

    def list_agents(self, format: str = "internal") -> list[Any]:
        """Lists available sub-agents from the agent registry."""
        try:
            from app.endpoints.shared import get_agent_registry
            import asyncio
            
            registry = get_agent_registry()
            # Need to run async code - check if we're already in an event loop
            try:
                loop = asyncio.get_running_loop()
                # Cannot use asyncio.run() in an existing event loop
                # Return empty list for now - this is a legacy method not heavily used
                return [] if format == "names" else []
            except RuntimeError:
                # No event loop - safe to use asyncio.run()
                agents_list = asyncio.run(registry.list_all())
                sub_agents = [agent for agent_id, agent in agents_list if agent.name != self.agent_name]
        except Exception:
            # Registry not available or error occurred - return empty list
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

    def get_tool_by_identifier(self, identifier: str) -> Tool | None:
        """
        Retrieves a tool by either ID or name for backward compatibility.

        Args:
            identifier: Either a tool ID (UUID) or tool name

        Returns:
            Tool instance if found, None otherwise
        """
        # Try ID first (UUIDs are longer and more specific)
        if len(identifier) > 30:  # UUIDs are 36 characters
            tool = self.get_tool_by_id(identifier)
            if tool:
                return tool

        # Fallback to name lookup
        return self.get_tool(identifier)

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Returns the list of tools formatted for OpenAI API."""
        logger.info(
            f"📋 get_openai_tools called for '{self.agent_name}': _tools_by_id has {len(self._tools_by_id)} tools"
        )
        if self._tools_by_id:
            logger.info(f"   First 5 tool IDs: {list(self._tools_by_id.keys())[:5]}")
            logger.info(f"   First 5 tool names: {[t.name for t in list(self._tools_by_id.values())[:5]]}")
        return [tool.get_tool_definition() for tool in self._tools_by_id.values()]

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        """
        Get tool definitions for LLM function calling - delegates to get_openai_tools.

        This method provides backward compatibility for code expecting get_tool_definitions.

        Returns:
            List of tool definitions in OpenAI function calling format
        """
        return self.get_openai_tools()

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
            return [tool.get_tool_definition() for tool in filtered_tools]
        elif format == "internal":
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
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
            return [
                {
                    "id": tool.id,
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.input_schema_openai or {},
                    "group": tool.group,
                    "tags": tool.tags or [],
                    "icon": tool.icon,
                    "icon_variant": getattr(tool, "icon_variant", None),
                    "icon_color": getattr(tool, "icon_color", None),
                    "animation_type": getattr(tool, "animation_type", None),
                    "examples": getattr(tool, "examples", []),
                }
                for tool in filtered_tools
            ]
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
            )

    @property
    def tools(self) -> dict[str, Tool]:
        """Returns the dictionary of registered tools (by name for backward compatibility)."""
        return self._tools_by_name
