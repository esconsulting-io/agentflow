"""
Shared exceptions for the decorators module.

This module contains exception classes used across agent and sub-agent decorators
to avoid duplication and provide consistent error handling.
"""


class InvalidAgentDefinitionError(Exception):
    """Exception raised for invalid agent definitions."""

    def __init__(self, agent_name: str, message: str):
        super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
        self.agent_name = agent_name


__all__ = ["InvalidAgentDefinitionError"]

