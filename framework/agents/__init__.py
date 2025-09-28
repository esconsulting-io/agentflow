"""
Agent Framework

This module provides agent classes for building intelligent AI agents.

Classes:
- BaseAgent: Legacy agent class with full feature set
- Agent: New streamlined agent class inheriting from Executable
"""

# from .base_agent import BaseAgent  # Temporarily disabled - using new Agent class
from framework.agents.agent import Agent

__all__ = ["Agent"]  # Temporarily disabled BaseAgent - using new Agent class
