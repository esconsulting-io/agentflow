"""
Tool Decorator Framework

This package provides the @tool decorator for defining agent tools.

Agent and sub-agent decorators have been removed in favor of database-driven
agent registration via AgentFactory. See agents/__init__.py for the new pattern.

Usage:
    from framework.decorators import tool

    @tool()
    def my_tool(x: int) -> str:
        return str(x)
"""

from framework.decorators.tool import tool

__all__ = ["tool"]
