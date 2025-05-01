# agent-server/framework/tool_manager.py
import inspect
import logging
from typing import Dict, List, Any, Optional, Callable, Type, Union

# Framework imports (adjust paths if needed)
try:
    from .base_tool import BaseTool
    from .decorators import RetryStrategy
    # Import enhanced logger and LogEventType
    from .enhanced_logger import get_logger, LogEventType
    logger = get_logger()
except ImportError:
    # Basic fallbacks for standalone testing or different structures
    print("Warning: Could not perform relative imports in tool_manager.py. Using basic fallbacks.")
    from base_tool import BaseTool # Assuming it's in the same dir for fallback
    from decorators import RetryStrategy # Assuming it's in the same dir for fallback
    logger = logging.getLogger(__name__)
    logging.basicConfig(level=logging.INFO)
    # Define a dummy LogEventType if import fails, to prevent immediate crash
    class LogEventType: SYSTEM_INFO = "SYSTEM_INFO"


class ToolManager:
    """Manages the registration and retrieval of tools for an agent."""

    def __init__(self, agent_name: str):
        """
        Initializes the ToolManager.

        Args:
            agent_name: The name of the agent this manager belongs to (for logging).
        """
        self._tools: Dict[str, BaseTool] = {}
        self.agent_name = agent_name
        # Using the shared enhanced logger instance
        self.logger = logger

    def register_tool(
        self,
        func: Callable[..., Any],
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        max_retries: Optional[int] = None,
        retry_strategy: Optional[Union[RetryStrategy, str]] = None,
        retry_delay: Optional[float] = None,
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
    ) -> BaseTool:
        """Registers a function as a tool."""
        tool_name = name or func.__name__
        if tool_name in self._tools:
            self.logger.warning(f"Tool '{tool_name}' already registered with agent '{self.agent_name}'. Overwriting.")

        tool_description = description or inspect.getdoc(func) or "No description provided."

        if isinstance(retry_strategy, str):
            try:
                retry_strategy = RetryStrategy(retry_strategy.lower())
            except ValueError:
                self.logger.warning(f"Invalid retry_strategy '{retry_strategy}' passed to register_tool for agent '{self.agent_name}'. Using default.")
                retry_strategy = None

        try:
            base_tool = BaseTool(
                func=func,
                name=tool_name,
                description=tool_description,
                tags=tags,
                group=group,
                max_retries=max_retries,
                retry_strategy=retry_strategy,
                retry_delay=retry_delay,
                backoff_factor=backoff_factor,
                retry_on_exceptions=retry_on_exceptions,
                max_retry_time=max_retry_time,
                examples=examples,
                param_descriptions=param_descriptions,
            )
            self._tools[tool_name] = base_tool
            self.logger.register_tool(tool_name, self.agent_name)
            self.logger.info(f"Registered tool '{tool_name}' with agent '{self.agent_name}' via ToolManager",
                       event=LogEventType.SYSTEM_INFO,
                       agent=self.agent_name,
                       tool=tool_name)
            return base_tool
        except Exception as e:
            self.logger.error(f"Failed to register tool '{tool_name}' with agent '{self.agent_name}' via ToolManager: {e}", exc_info=True)
            raise

    def list_tools(self, format: str = 'openai') -> List[Any]:
        """Lists available tools in the specified format."""
        if format == 'openai':
            # Return the schema suitable for OpenAI API calls
            return self.get_openai_tools()
        elif format == 'internal':
            # Return a more detailed internal representation
            return [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "tags": tool.tags,
                    "group": tool.group,
                    # Add other relevant BaseTool attributes if needed
                }
                for tool in self._tools.values()
            ]
        elif format == 'names':
            # Return just the names of the tools
            return [tool.name for tool in self._tools.values()]
        else:
             raise ValueError(f"Unsupported format for list_tools: {format}")

    def get_tool(self, tool_name: str) -> Optional[BaseTool]:
        """Retrieves a registered tool instance by name."""
        return self._tools.get(tool_name)

    def get_openai_tools(self) -> List[Dict[str, Any]]:
        """Returns the list of tools formatted for OpenAI API."""
        return [tool.get_tool_response_schema() for tool in self._tools.values()]

    @property
    def tools(self) -> Dict[str, BaseTool]:
        """Returns the dictionary of registered tools."""
        return self._tools
