"""Give agents actionable context when Slack history is unavailable."""

from __future__ import annotations

import asyncio

from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED, MAIN_AGENT_NAME
from framework.context.tool_context import get_bearer_token
from framework.prompts.block_registry import PromptBlockEmpty, PromptContext, prompt_block
from framework.services.slack_integration_service import (
    SLACK_APP_INTEGRATION_ID,
    resolve_slack_dependency_availability,
)
from framework.tools.integration_dependencies import ToolIntegrationDependency

_SLACK_HISTORY_DEPENDENCY = ToolIntegrationDependency(
    provider_id=SLACK_APP_INTEGRATION_ID,
    capability="message_history",
)
_OUTDATED_PERMISSION_REASONS = frozenset({"missing_scope", "missing_scope_metadata"})
_DISCONNECTED_REASONS = frozenset({"missing", "missing_token"})
_SLACK_STATUS_LOOKUP_TIMEOUT_SECONDS = 1.5


@prompt_block(
    agents=[MAIN_AGENT_NAME, "SlackAgent"],
    category="context",
    scope="turn",
    no_cache=True,
    description="Explain unavailable Slack history and the user action required to restore it.",
)
async def render(ctx: PromptContext | None = None) -> str:
    ctx = ctx or PromptContext.current(agent_name=MAIN_AGENT_NAME)
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED or not ctx.tenant_id or not get_bearer_token():
        raise PromptBlockEmpty()

    try:
        availability = await asyncio.wait_for(
            resolve_slack_dependency_availability(
                ctx.tenant_id,
                _SLACK_HISTORY_DEPENDENCY,
            ),
            timeout=_SLACK_STATUS_LOOKUP_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise PromptBlockEmpty() from None
    if availability.available:
        raise PromptBlockEmpty()

    if availability.reason_code in _OUTDATED_PERMISSION_REASONS:
        return (
            "Slack access status: Slack is still connected, but channel and thread history are unavailable "
            "because the current authorization does not include the required history permissions. Tell the user "
            "to update Slack permissions from the integration settings of the platform that owns the connection. "
            "Do not describe Slack as disconnected or the Slack tool as broken."
        )

    if availability.reason_code in _DISCONNECTED_REASONS:
        return (
            "Slack access status: Slack is not connected with usable credentials, so channel and thread history "
            "are unavailable. Ask the user to connect Slack from their integration settings."
        )

    raise PromptBlockEmpty()
