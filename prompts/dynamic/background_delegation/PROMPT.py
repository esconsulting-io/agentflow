"""Background sub-agent delegation guidance for the orchestrator.

Only rendered when background dispatch is actually available for the current
request: it needs tenant + user context AND an INTERNAL_API_TOKEN, the same
prerequisites ``_require_background_internal_auth`` enforces before a
non-blocking sub-agent dispatch. Without them the parent-facing background
tools cannot run, so this block omits itself to keep those tokens off every
MainAgent turn where background work is impossible.
"""

from __future__ import annotations

from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.services.graphql_client import get_internal_api_token

_GUIDANCE = (
    "Sub-agent calls are blocking by default: you wait for the result inside your current turn. "
    "Dispatch a sub-agent in the background (non-blocking) only for long-running, independent work "
    "the user should not wait on; keep short or dependent work blocking. "
    "You are notified automatically when a background sub-agent finishes — do not repeatedly check "
    "whether it has completed. While one runs, use fetch_sub_agent_progress to "
    "check on it without interrupting it, and message_sub_agent to send steering, corrections, or "
    "additional instructions."
)


@prompt_block(
    agents=[MAIN_AGENT_NAME],
    category="core",
    description="How to dispatch and manage background sub-agents, shown only when background dispatch is available.",
)
async def render() -> str:
    if not (get_tenant_id() and get_user_id() and get_internal_api_token()):
        raise PromptBlockEmpty()
    return _GUIDANCE
