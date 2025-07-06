"""
Modern Decorator Framework

This package provides clean, readable decorators for defining agents and tools.
Each decorator type is in its own module for better organization and maintainability.

Usage:
    from framework.decorators import tool, agent, register_agent
    
    @tool()
    def my_tool(x: int) -> str:
        return str(x)
    
    @agent(name="MyAgent")
    class MyAgent(BaseAgent):
        pass
"""

from .tool import tool
from .agent import agent  
from .sub_agent import register_agent

__all__ = [
    'tool',
    'agent', 
    'register_agent'
] 