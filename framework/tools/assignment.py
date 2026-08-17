"""Canonical ownership values for persisted agent-tool assignments."""

from typing import Literal

ToolAssignmentSource = Literal["system_default", "user"]

SYSTEM_DEFAULT_ASSIGNMENT_SOURCE: ToolAssignmentSource = "system_default"
USER_ASSIGNMENT_SOURCE: ToolAssignmentSource = "user"
TOOL_ASSIGNMENT_SOURCES: frozenset[str] = frozenset({SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE})
