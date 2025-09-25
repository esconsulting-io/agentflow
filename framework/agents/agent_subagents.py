"""
Agent Sub-Agents Module - Sub-Agent Management

This module provides sub-agent management functionality for agents.

Key Responsibilities:
- Sub-agent registration and discovery
- Sub-agent calling and execution
- Tool wrapper generation for sub-agents
- Sub-agent management and listing
"""

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from framework.agents.agent_base import AgentBase

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()


class AgentSubAgents:
    """
    Mixin class providing sub-agent management functionality for agents.

    This class handles:
    - Sub-agent registration and management
    - Sub-agent calling and execution
    - Tool wrapper generation for SubAgent instances
    - Sub-agent lookup and listing
    """

    def register_sub_agent(self, agent: "AgentBase") -> None:
        """
        Register a sub-agent that this agent can call.

        This method handles both decorated and undecorated sub-agents,
        ensuring they're properly registered as tools with the tool manager.

        Args:
            agent: Agent instance to register as sub-agent
        """
        # Ensure initialized before agent operations
        self._ensure_initialized()

        if not hasattr(agent, "name") or not agent.name:
            raise ValueError(f"Agent must have a name: {agent}")

        # Check for duplicates - handle gracefully instead of throwing error
        if agent.name in self._sub_agents:
            logger.warning(
                f"Sub-agent '{agent.name}' is already registered for agent '{self.name}' - skipping duplicate registration"
            )
            return

        # Store in local registry for direct access
        self._sub_agents[agent.name] = agent

        # Register as tool with tool manager if it's a SubAgent
        from framework.agents.sub_agent import SubAgent

        if isinstance(agent, SubAgent):
            # This is a SubAgent - register it as a tool
            from framework.tools.tool import Tool

            # Create a tool wrapper for the sub-agent that streams all nested events
            async def sub_agent_tool_wrapper(
                message: str = "",
                additional_context: str = "",
                parent_call_id: str | None = None,
                root_call_id: str | None = None,
                verbose: bool = True,
                conversation_id: str | None = None,
                message_id: str | None = None,
                reset_conversation_history: bool | None = None,
                **kwargs,
            ):
                """Wrapper to call sub-agent as a tool and stream all nested events."""
                final_result = None

                # Execute the sub-agent using execute_as_tool and yield all events
                # This enables full observability of nested tool calls in the frontend
                async for event in agent.execute_as_tool(
                    message=message,
                    additional_context=additional_context,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    verbose=verbose,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    reset_conversation_history=reset_conversation_history,
                    **kwargs,
                ):
                    # Yield each event for frontend observability
                    yield event

                    # Capture final result from sub-agent END event
                    if (
                        event.type == EventType.END
                        and event.call_id.startswith("sub_agent_")
                        and isinstance(event.content, dict)
                        and "result" in event.content
                    ):
                        final_result = event.content["result"]

                # Yield the result as raw content so Tool wraps it in DELTA with wrapper's call_id
                if final_result is not None:
                    yield final_result

            # Get the tool schema from the sub-agent
            tool_schema = agent.tool_schema

            # Get approval configuration from sub-agent decorator
            approval_config = None
            if hasattr(agent.__class__, "_agent_config"):
                agent_config = agent.__class__._agent_config
                approval_config = agent_config.get("approval_config")

            # Create tool instance
            sub_agent_tool = Tool(
                func=sub_agent_tool_wrapper,
                name=agent.name,
                description=agent.description or f"Sub-agent: {agent.name}",
                callable_type=ExecutionType.SUB_AGENT,
                args_schema=tool_schema,
                icon=getattr(agent, "icon", None),  # Preserve sub-agent icon
                sub_agent_instance=agent,  # Store reference to the sub-agent instance
                approval_config=approval_config,  # Add approval configuration
            )

            # Register with tool manager
            self.tool_manager.register_tool(sub_agent_tool)

            logger.debug(
                f"Registered sub-agent '{agent.name}' as tool with agent '{self.name}'"
            )
        else:
            logger.debug(
                f"Registered agent '{agent.name}' as sub-agent (not tool-callable) with agent '{self.name}'"
            )

    def register_sub_agents(self, agents: list[Any]) -> None:
        """
        Register multiple sub-agents for this agent to use.

        Args:
            agents: List of Agent or SubAgent instances to register as sub-agents
        """
        for agent in agents:
            self.register_sub_agent(agent)

    def list_sub_agents(self) -> list[str]:
        """List all registered sub-agent names."""
        return list(self._sub_agents.keys())

    def get_sub_agents(self) -> list:
        """Return all registered sub-agent objects."""
        return list(self._sub_agents.values())

    def get_sub_agent_by_identifier(self, identifier: str) -> Optional["AgentBase"]:
        """
        Get a sub-agent by name or ID.

        Args:
            identifier: Sub-agent name or ID (UUID)

        Returns:
            Sub-agent instance if found, None otherwise
        """
        # Primary: lookup by name (sub-agents are stored by name)
        if identifier in self._sub_agents:
            return self._sub_agents.get(identifier)

        # Fallback: lookup by ID across registered sub-agents
        for sub_agent in self._sub_agents.values():
            if (
                hasattr(sub_agent, "id")
                and getattr(sub_agent, "id", None) == identifier
            ):
                return sub_agent

        return None

    async def call_sub_agent(
        self,
        agent_name: str,
        message: str,
        context: ExecutionContext,
        conversation_history: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[Event]:
        """
        Call a registered sub-agent and stream its events.

        Args:
            agent_name: Name of the sub-agent to call
            message: Message to send to the sub-agent
            context: Execution context
            conversation_history: Optional conversation history to pass to sub-agent

        Yields:
            Events from sub-agent execution
        """
        # Get sub-agent from local registry
        if agent_name not in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent_name}' not found")

        sub_agent = self._sub_agents[agent_name]

        # Call the sub-agent directly via run() - let errors bubble up
        async for event in sub_agent.run(
            input=message,
            call_id=build_call_id("subagent"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,  # Use same verbose setting as parent agent
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=conversation_history,
        ):
            yield event
