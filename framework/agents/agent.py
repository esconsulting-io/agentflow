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
    - AgentExecution: Main execution engine and LLM conversations
    - AgentSubAgents: Sub-agent management and calling

    Agents can:
    - Register and execute tools
    - Register and call sub-agents
    - Maintain conversations with LLMs
    - Stream events for real-time updates
    - Execute AI capabilities (planning, retrieval, reasoning, reflection)

    All execution follows the Executable protocol with proper event streaming.
    """

    def __init__(self, *args, **kwargs):
        """Initialize the Agent with all mixin functionality."""
        # Initialize the base class which will handle all the initialization
        super().__init__(*args, **kwargs)

    # The mixins provide all the methods, so we just need to ensure
    # any method resolution order conflicts are handled properly.
    # Since the mixins are designed to be independent, there should be
    # no conflicts.

    def __repr__(self) -> str:
        """String representation of the agent."""
        return f"Agent(name='{self.name}', tools={len(self.list_tools())}, sub_agents={len(self.list_sub_agents())})"


# For backward compatibility, ensure the Agent class has the expected interface
# This preserves all existing functionality while using the new modular structure
__all__ = ["Agent"]
