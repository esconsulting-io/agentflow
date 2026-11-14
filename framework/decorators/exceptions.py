"""The error ``@tool``, ``@agent`` and ``@sub_agent`` raise for a definition they cannot build."""

from typing import Literal

DefinitionKind = Literal["tool", "agent", "sub-agent"]


class InvalidDefinitionError(ValueError):
    """A tool, agent or sub-agent whose decorator arguments or docstring do not form a valid definition."""

    def __init__(self, kind: DefinitionKind, name: str, message: str):
        super().__init__(f"Invalid {kind} '{name}': {message}")
