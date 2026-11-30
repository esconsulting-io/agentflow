"""Prior extension import path for the Slack channel implementation."""

from framework.slack.workspace_access import (
    SlackWorkspaceAccessError,
    SlackWorkspaceAccessService,
    SlackWorkspaceMember,
)

__all__ = ["SlackWorkspaceAccessError", "SlackWorkspaceAccessService", "SlackWorkspaceMember"]
