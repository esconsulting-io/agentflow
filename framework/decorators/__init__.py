"""
Modern Decorator Framework

This package provides clean, readable decorators for defining agents, sub-agents, and tools.
Each decorator type is in its own module for better organization and maintainability.

Usage:
    from framework.decorators import tool, agent, sub_agent, register_agent

    # Regular agent (master agent, orchestrator)
    @agent(name="MasterAgent", description="Main orchestrator agent")
    class MasterAgent(Agent):
        pass

    # Sub-agent (tool-callable, can be auto-registered)
    @sub_agent(name="ResearchAgent", master_agents=["MasterAgent"])
    class ResearchAgent(SubAgent):
        pass

    # Tool
    @tool()
    def my_tool(x: int) -> str:
        return str(x)
"""

from framework.decorators.agent import agent
from framework.decorators.sub_agent import register_agent, sub_agent
from framework.decorators.tool import tool

__all__ = ["tool", "agent", "sub_agent", "register_agent"]
