"""Canonical ownership values and override keys for persisted agent-tool assignments."""

from typing import Literal

ToolAssignmentSource = Literal["system_default", "user"]

SYSTEM_DEFAULT_ASSIGNMENT_SOURCE: ToolAssignmentSource = "system_default"
USER_ASSIGNMENT_SOURCE: ToolAssignmentSource = "user"
TOOL_ASSIGNMENT_SOURCES: frozenset[str] = frozenset({SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE})

# ``agent_tools.config`` keys an agent's assignment sets to override the tool's catalog approval and timeout.
ASSIGNMENT_OVERRIDE_KEYS: frozenset[str] = frozenset({"require_approval", "approval_timeout", "execution_timeout"})
