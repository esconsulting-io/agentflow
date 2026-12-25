"""Slack bot, installation and user-link rows, as the API layer names them.

The Slack endpoints annotate the rows the Slack services return with these names, so they never import the ORM
models (LAYER-2).
"""

from typing import TypeAlias

from agentflow_core.database.migration_models import SlackBot, SlackInstallation, SlackUserLink

SlackBotRecord: TypeAlias = SlackBot
"""A stored tenant Slack bot row."""

SlackInstallationRecord: TypeAlias = SlackInstallation
"""A stored Slack workspace installation row."""

SlackUserLinkRecord: TypeAlias = SlackUserLink
"""A stored link between a Slack workspace user and an AgentFlow user."""
