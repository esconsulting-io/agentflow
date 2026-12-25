"""Ownership shared by catalog resources and the portable agent-tool override keys."""

from enum import StrEnum
from typing import Literal


class AssignmentSource(StrEnum):
    SYSTEM_DEFAULT = "system_default"
    USER = "user"


ToolAssignmentSource = Literal["system_default", "user"]

# Keys in agent_tools.config that override the tool's catalog approval and timeout settings.
ASSIGNMENT_OVERRIDE_KEYS: frozenset[str] = frozenset({"require_approval", "approval_timeout", "execution_timeout"})
