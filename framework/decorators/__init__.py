"""
Tool and Agent Decorator Framework

This package provides decorators for defining agents, sub-agents, and tools.

Usage:
    from framework.decorators import tool, agent, sub_agent

    @tool()
    def my_tool(x: int) -> str:
        return str(x)

    @agent(name="MyAgent")
    class MyAgent(Agent):
        pass

    @sub_agent(description="My sub-agent")
    class MySubAgent(SubAgent):
        pass
"""

from framework.decorators.tool import tool
from framework.decorators.agent import agent
from framework.decorators.sub_agent import sub_agent

__all__ = ["tool", "agent", "sub_agent"]
