"""
Agent Framework

This module provides agent classes for building intelligent AI agents.

Classes:
- Agent: Agent class inheriting from Executable
- SubAgent: Agent subclass exposed as a parent-callable tool
"""

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent

__all__ = ["Agent", "SubAgent"]
