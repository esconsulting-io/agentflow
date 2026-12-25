# expect: ORG-2/re-export-shim
"""Legacy import path kept for old callers."""

from agentflow_core.slack.workspace_access import SlackWorkspaceAccessError, SlackWorkspaceAccessService

__all__ = ["SlackWorkspaceAccessError", "SlackWorkspaceAccessService"]
