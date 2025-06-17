# agent-server/framework/tools/tool_manager.py
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

# Framework imports (now assuming they succeed in integrated app)
from .base_tool import BaseTool
from framework.streaming.enhanced_logger import LogEventType, get_logger # Import logger directly

logger = get_logger() # Initialize logger directly


class ToolManager:
    """Manages the registration and retrieval of tools for an agent."""

    def __init__(self, agent_name: str):
        """
        Initializes the ToolManager.

        Args:
            agent_name: The name of the agent this manager belongs to (for logging).
        """
        self._tools: dict[str, BaseTool] = {}
        self.agent_name = agent_name
        self.logger = logger # Keep logger instance

    def register_tool(
        self,
        tool_instance: BaseTool # Expect pre-instantiated BaseTool
    ):
        """
        Registers a pre-instantiated BaseTool instance for the agent.
        Uniqueness check should be performed by the caller (e.g., BaseAgent).
        """
        if not isinstance(tool_instance, BaseTool):
            raise TypeError(f"Expected a BaseTool instance, got {type(tool_instance)}")

        tool_name = tool_instance.name

        try:
            self._tools[tool_name] = tool_instance # Directly store the instance
            self.logger.debug(
                f"Tool '{tool_name}' ({tool_instance.callable_type}) registered with agent '{self.agent_name}'. Schema: {tool_instance.args_schema.__name__ if tool_instance.args_schema else 'None'}",
                agent=self.agent_name,
                tool=tool_name
            )
        except Exception as e:
            self.logger.error(
                f"Unexpected error storing tool '{tool_name}' in ToolManager for agent '{self.agent_name}': {e}",
                exc_info=True,
                agent=self.agent_name,
                tool=tool_name
            )
            raise

    def list_tools(self, format: str = "openai") -> list[Any]:
        """Lists available tools in the specified format."""
        if format == "openai":
            return self.get_openai_tools()
        elif format == "internal":
            return [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema_openai": tool.input_schema_openai,
                    "callable_type": tool.callable_type,
                    "tags": tool.tags,
                    "group": tool.group,
                    "icon": tool.icon,
                }
                for tool in self._tools.values()
            ]
        elif format == "names":
            return list(self._tools.keys())
        else:
            raise ValueError(f"Unsupported format for list_tools: {format}")

    def list_agents(self, format: str = "internal") -> list[Any]:
        """Lists available sub-agents from the agent registry."""
        from framework.registry import agent_registry
        
        # Get all agents except the current one
        sub_agents = [
            agent for name, agent in agent_registry.items()
            if name != self.agent_name
        ]
        
        if format == "internal":
            return [
                {
                    "name": agent.name,
                    "description": getattr(agent, 'description', None),
                    "icon": getattr(agent, 'icon', None),
                    "tool_count": len(agent.tool_manager.list_tools()),
                }
                for agent in sub_agents
            ]
        elif format == "names":
            return [agent.name for agent in sub_agents]
        else:
            raise ValueError(f"Unsupported format for list_agents: {format}")

    def get_tool(self, tool_name: str) -> BaseTool | None:
        """Retrieves a registered tool instance by name."""
        return self._tools.get(tool_name)

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Returns the list of tools formatted for OpenAI API."""
        return [tool.get_tool_definition() for tool in self._tools.values()]

    @property
    def tools(self) -> dict[str, BaseTool]:
        """Returns the dictionary of registered tools."""
        return self._tools
