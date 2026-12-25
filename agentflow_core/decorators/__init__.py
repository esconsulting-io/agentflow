"""Decorators that define agents, sub-agents and tools: ``@agent``, ``@sub_agent`` and ``@tool``.

Example::

    from framework.decorators import agent, sub_agent, tool

    @tool(auth="internal")
    def format_number(x: int) -> str:
        '''Format a number as text.

        Args:
            x: Number to format.
        '''
        return str(x)

    @agent(name="MyAgent", description="My agent")
    class MyAgent(Agent):
        pass

    @sub_agent(description="My sub-agent", parents=["MyAgent"])
    class MySubAgent(SubAgent):
        pass
"""

from agentflow_core.decorators.agent import agent
from agentflow_core.decorators.sub_agent import sub_agent
from agentflow_core.decorators.tool import tool

__all__ = ["tool", "agent", "sub_agent"]
