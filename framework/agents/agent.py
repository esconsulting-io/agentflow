"""
Refactored Agent Framework

This module provides the main Agent class that combines all agent functionality
through a mixin pattern. The Agent class now inherits from specialized mixins
that handle different aspects of agent functionality.

Key Features:
1. **Tool Management**: Register and execute tools with proper event streaming
2. **Sub-Agent Support**: Register and call other agents as sub-agents
3. **LLM Integration**: Direct integration with language models
4. **AI Capabilities**: Planning, retrieval, reasoning, and reflection
5. **Clean Event System**: Uses Event objects instead of complex MessageChunk system

- Agents orchestrate tools and other agents
- All execution follows the Executable protocol (run() → _do() → events)
"""

from framework.agents.agent_base import AgentBase
from framework.agents.agent_capabilities import AgentCapabilities
from framework.agents.agent_execution import AgentExecution
from framework.agents.agent_subagents import AgentSubAgents
from framework.agents.agent_tools import AgentTools


class Agent(AgentBase, AgentTools, AgentCapabilities, AgentExecution, AgentSubAgents):
    """
    Main Agent class that provides comprehensive agent capabilities.

    This class combines all agent functionality through multiple inheritance
    from specialized mixin classes:

    - AgentBase: Core interface, initialization, and basic properties
    - AgentTools: Tool management and execution
    - AgentCapabilities: AI capabilities (plan, retrieve, reason, reflect)
    - AgentExecution: Main execution engine and conversation handling
    - AgentSubAgents: Sub-agent management and calling

    All mixins are designed to work together seamlessly while maintaining
    clear separation of concerns. The Agent class preserves full backward
    compatibility with the original monolithic implementation.

    Usage:
        # Create and use an agent exactly as before
        agent = Agent(name="MyAgent", description="A helpful agent")

        # All original methods work unchanged
        agent.register_tool(my_tool)
        result = await agent.chat("Hello, how can you help?")

        # Access to specialized functionality through the same interface
        planning_result = await agent.plan("What should I do today?")
        retrieval_result = await agent.retrieve("company policies")
    """

    def __init__(self, *args, **kwargs):
        """Initialize the Agent with all mixin capabilities."""
        # Initialize all parent classes
        # The MRO (Method Resolution Order) ensures proper initialization
        super().__init__(*args, **kwargs)

    async def _do(self, *args, **kwargs):
        """
        Implement the abstract _do method from Executable.
        
        This delegates to the agent_original implementation which has the complete
        conversation flow with tool execution.
        """
        # Use the complete implementation from agent_original
        from .agent_original import Agent as OriginalAgent
        
        # Temporarily delegate to the original implementation
        async for event in OriginalAgent._do(self, *args, **kwargs):
            yield event

    def __repr__(self) -> str:
        """String representation of the agent."""
        return f"Agent(name='{self.name}', tools={len(self.list_tools())}, sub_agents={len(self.list_sub_agents())})"


# For backward compatibility, ensure the Agent class has the expected interface
# This preserves all existing functionality while using the new modular structure
__all__ = ["Agent"]
