"""
Agent Tools Module - Tool Management and Execution

This module provides tool management functionality for agents, including:
- Tool registration and discovery
- Tool execution with retry logic
- Tool definitions for LLM function calling
- Tool processing and streaming

Key Responsibilities:
- Register and manage tools for agents
- Execute tool calls with proper event streaming
- Handle tool retry configuration
- Process tool call deltas from LLM streaming
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Union

if TYPE_CHECKING:
    from framework.tools.tool import Tool

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id
from framework.utils.serialization import json_serialize_fallback

logger = get_logger()


class AgentTools:
    """
    Mixin class providing tool management functionality for agents.

    This class handles:
    - Tool registration and discovery
    - Tool execution with proper error handling
    - Tool definitions for LLM function calling
    - Tool call processing and streaming
    """

    def _register_agent_specific_tools(self) -> None:
        """
        Register tools specifically designed for this agent instance.

        This method looks for tools in the global registry that target this specific agent
        by name and registers them with the agent's tool manager. This allows for
        agent-specific tool discovery and registration.

        Uses shared tool instances from the global registry to prevent duplication.
        """
        try:
            # Import the global registry
            from framework.registry import global_tool_registry

            # Get tools specifically registered for this agent
            agent_tools = global_tool_registry.get_tools_for_agent(self.name)

            if agent_tools:
                registered_count = 0
                for tool_name, tool_instance in agent_tools.items():
                    try:
                        # Register the shared tool instance
                        self.tool_manager.register_tool(tool_instance)
                        registered_count += 1
                        logger.debug(
                            f"Registered agent-specific tool '{tool_name}' for agent '{self.name}'"
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to register agent-specific tool '{tool_name}' for agent '{self.name}': {e}"
                        )

                logger.debug(
                    f"Registered {registered_count} agent-specific tools for agent '{self.name}'"
                )
            else:
                logger.debug(f"No agent-specific tools found for agent '{self.name}'")

        except ImportError as e:
            logger.debug(
                f"Global tool registry not available for agent '{self.name}': {e}"
            )
        except Exception as e:
            logger.warning(
                f"Error registering agent-specific tools for agent '{self.name}': {e}"
            )

    def reload_tools_from_registry(self) -> int:
        """
        Reload tools from the global registry.

        This method re-registers all capability tools and agent-specific tools
        from the global registry, which is useful when new tools have been
        dynamically loaded.

        Returns:
            Number of tools reloaded
        """
        try:
            # Clear existing tools and re-register from registry
            initial_count = len(self.list_tools())

            # Re-register capability tools
            self._register_capability_tools()

            # Re-register agent-specific tools
            self._register_agent_specific_tools()

            final_count = len(self.list_tools())
            reloaded_count = final_count - initial_count

            logger.debug(
                f"Reloaded {reloaded_count} tools for agent '{self.name}' (total: {final_count})"
            )
            return reloaded_count

        except Exception as e:
            logger.warning(f"Error reloading tools for agent '{self.name}': {e}")
            return 0

    def register_tool(self, tool: "Tool") -> None:
        """
        Register a tool for this agent to use.

        Args:
            tool: Tool instance to register
        """
        # Ensure initialized before tool operations
        self._ensure_initialized()

        if not hasattr(tool, "name") or not tool.name:
            raise ValueError(f"Tool must have a name: {tool}")

        if not hasattr(tool, "id") or not tool.id:
            raise ValueError(f"Tool must have an ID: {tool}")

        # Check for duplicates using tool ID (allows same-named tools with different IDs)
        if self.tool_manager.has_tool_id(tool.id):
            raise ValueError(
                f"Duplicate tool ID: Tool with ID '{tool.id}' is already registered for agent '{self.name}'."
            )

        # Register in ToolManager only (consolidated registry)
        self.tool_manager.register_tool(tool)

    def register_tools(self, tools: list["Tool"]) -> None:
        """
        Register multiple tools for this agent to use.

        Args:
            tools: List of Tool instances to register
        """
        for tool in tools:
            self.register_tool(tool)

    def list_tools(self) -> list[str]:
        """List all registered tool names."""
        try:
            # Ensure initialized before accessing tool_manager
            self._ensure_initialized()
            return self.tool_manager.list_tools(format="names")
        except Exception as e:
            logger.warning(f"Failed to list tools for agent '{self.name}': {e}")
            return []

    def get_tools(self) -> list:
        """Return all registered tool objects."""
        return self.tool_manager.list_tools(format="objects")

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        """Get tool definitions for LLM function calling."""
        return self.tool_manager.get_openai_tools()

    async def call_tool(
        self,
        tool_or_name: Union[str, "Tool"],
        arguments: dict[str, Any],
        context: ExecutionContext | None = None,
    ) -> AsyncIterator[Event]:
        """
        Call a tool directly and stream its events.

        Args:
            tool_or_name: Either a tool name (str) for registered tools, or a Tool object
            arguments: Dictionary of arguments to pass to the tool
            context: Optional execution context (creates minimal one if not provided)

        Yields:
            Events from tool execution

        Examples:
            # Using registered tool by name
            async for event in agent.call_tool("calculator", {"operation": "add", "a": 5, "b": 3}):

            # Using tool object directly
            tool = Tool(name="my_tool", func=lambda x: x * 2)
            async for event in agent.call_tool(tool, {"x": 5}):
        """
        # Ensure initialized
        self._ensure_initialized()

        # Handle both tool object and tool name
        if isinstance(tool_or_name, str):
            # Look up registered tool by name
            tool = self.tool_manager.get_tool(tool_or_name)
            if tool is None:
                raise ValueError(
                    f"Tool '{tool_or_name}' not found. Available tools: {self.list_tools()}"
                )
            tool_name = tool_or_name
        else:
            # Use tool object directly
            tool = tool_or_name
            tool_name = tool.name

        # Create minimal context if not provided
        if context is None:
            tool_call_id = build_call_id("tool")
            context = ExecutionContext(
                call_id=tool_call_id,
                parent_call_id=None,
                root_call_id=None,
                stream=True,
                verbose=False,
                conversation_id=build_call_id("tool"),
                message_id=build_call_id("tool"),
                conversation_history=[],
            )

        # Call the tool directly via run() - let errors bubble up
        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=build_call_id(f"tool_{tool_name}"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=getattr(context, "conversation_history", []),
        ):
            yield event

    async def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        content: str = "",
        model_override: str | None = None,
        temperature_override: float | None = None,
        enable_retrieval: bool | None = None,
        enable_planning: bool | None = None,
        enable_reasoning: bool | None = None,
        enable_reflection: bool | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute tool calls concurrently and stream events to client.

        Args:
            tool_calls: List of tool calls in OpenAI format
            context: Execution context

        Yields:
            Events from tool execution (tools emit their own events)
        """
        if not tool_calls:
            return

        # Add assistant message with tool calls to conversation history FIRST
        # This ensures OpenAI's required conversation format is maintained
        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": content,
                "tool_calls": tool_calls,
            }
        )

        tool_names = [tc["function"]["name"] for tc in tool_calls]

        # Use a queue to collect events from all tools
        event_queue = asyncio.Queue()
        tool_results = {}
        completed_tools = set()

        # Track error information for final result
        has_errors = False
        error_details = []

        async def execute_single_tool(tool_call):
            nonlocal has_errors  # Allow modification of outer scope variable
            tool_name = tool_call["function"]["name"]
            tool_call_id = tool_call["id"]

            # Check if it's a regular tool
            tool = self.tool_manager.get_tool(tool_name)
            if tool is not None:
                try:
                    # Check if this is a sub-agent tool (tool name matches a registered sub-agent)
                    is_sub_agent_tool = tool_name in self._sub_agents

                    if is_sub_agent_tool:
                        # For sub-agent tools, use specialized handling (implementation truncated for space)
                        # This would include the complex sub-agent tool execution logic
                        # that handles event re-parenting and streaming
                        pass
                    else:
                        # Regular tool execution
                        async for event in tool.run(
                            input=tool_call["function"]["arguments"],
                            call_id=tool_call_id,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            stream=context.stream,
                            verbose=context.verbose,
                            conversation_id=context.conversation_id,
                            message_id=context.message_id,
                            conversation_history=context.conversation_history,
                        ):
                            await event_queue.put(event)

                except Exception as e:
                    has_errors = True
                    error_msg = f"Error executing tool '{tool_name}': {str(e)}"
                    error_details.append(error_msg)
                    logger.error(error_msg)

                    # Put error event in queue
                    await event_queue.put(
                        Event.error(
                            call_id=tool_call_id,
                            content={"error": error_msg},
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                        )
                    )
            else:
                has_errors = True
                error_msg = f"Tool '{tool_name}' not found"
                error_details.append(error_msg)
                await event_queue.put(
                    Event.error(
                        call_id=tool_call_id,
                        content={"error": error_msg},
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                    )
                )

            completed_tools.add(tool_call_id)

        # Execute all tools concurrently
        tasks = [execute_single_tool(tc) for tc in tool_calls]

        # Start all tasks
        for task in tasks:
            asyncio.create_task(task)

        # Process events from queue until all tools complete
        while len(completed_tools) < len(tool_calls):
            try:
                # Wait for next event with timeout
                event = await asyncio.wait_for(event_queue.get(), timeout=1.0)

                # Collect tool results from END events
                if event.type == EventType.END and isinstance(event.content, dict):
                    tool_results[event.call_id] = event.content.get("result", "")

                yield event

            except asyncio.TimeoutError:
                # Continue waiting if not all tools are done
                continue

        # Drain any remaining events
        try:
            while not event_queue.empty():
                event = event_queue.get_nowait()
                if event.type == EventType.END and isinstance(event.content, dict):
                    tool_results[event.call_id] = event.content.get("result", "")
                yield event
        except asyncio.QueueEmpty:
            pass

        # Add tool results to conversation history
        for tool_call in tool_calls:
            tool_call_id = tool_call["id"]
            result = tool_results.get(tool_call_id, "")

            context.conversation_history.append(
                {
                    "role": MessageRole.TOOL,
                    "tool_call_id": tool_call_id,
                    "content": str(result),
                }
            )

    def _process_tool_call_deltas(
        self, tool_call_deltas: list[dict[str, Any]], tool_calls_buffer: dict[str, Any]
    ) -> None:
        """
        Process streaming tool call deltas from LLM and update buffer.

        Args:
            tool_call_deltas: List of tool call deltas from LLM streaming
            tool_calls_buffer: Buffer to accumulate tool call data
        """
        if not tool_call_deltas:
            return

        for delta in tool_call_deltas:
            index = delta.get("index")
            if index is None:
                continue

            # Initialize tool call entry if needed
            if index not in tool_calls_buffer:
                tool_calls_buffer[index] = {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                }

            # Update tool call data
            if "id" in delta and delta["id"] is not None:
                tool_calls_buffer[index]["id"] = delta["id"]

            if "function" in delta:
                function_delta = delta["function"]
                if "name" in function_delta and function_delta["name"] is not None:
                    tool_calls_buffer[index]["function"]["name"] += function_delta[
                        "name"
                    ]
                if (
                    "arguments" in function_delta
                    and function_delta["arguments"] is not None
                ):
                    tool_calls_buffer[index]["function"]["arguments"] += function_delta[
                        "arguments"
                    ]
