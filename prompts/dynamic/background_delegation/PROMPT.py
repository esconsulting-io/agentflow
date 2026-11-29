"""Background sub-agent delegation guidance for the orchestrator.

Only rendered when background dispatch is actually available for the current
request: it needs tenant + user context AND an INTERNAL_API_TOKEN, the same
prerequisites ``_require_background_internal_auth`` enforces before a
non-blocking sub-agent dispatch. Without them the parent-facing background
tools cannot run, so this block omits itself to keep those tokens off every
MainAgent turn where background work is impossible. The messaging and cancel
sentences render only when their tools are enabled, and the scope key varies
per tool so cached content never leaks across availability states.
"""

from __future__ import annotations

from framework.context.tool_context import get_tenant_id, get_user_id
from framework.prompts.block_registry import PromptBlockEmpty, PromptContext, SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import make_tool_scope_key, tools_available
from framework.services.internal_service_credentials import get_internal_api_token

_DELEGATION_TOOL = "get_agent_progress"
_MESSAGING_TOOL = "message_agent"
_CANCEL_TOOL = "stop_agent"

_delegation_tool_scope_key = make_tool_scope_key(_DELEGATION_TOOL)
_messaging_tool_scope_key = make_tool_scope_key(_MESSAGING_TOOL)
_cancel_tool_scope_key = make_tool_scope_key(_CANCEL_TOOL)


def _background_delegation_scope_key() -> str:
    return f"{_delegation_tool_scope_key()}|{_messaging_tool_scope_key()}|{_cancel_tool_scope_key()}"


_BASE_GUIDANCE = (
    "Honor the requester's explicitly required supported execution mode on the calls it governs. "
    "Pass that constraint in each affected child brief when it also governs further delegation. "
    "When no mode is specified, sub-agent calls are blocking by default: you wait for the result inside "
    "your current turn, but a scoped sub-agent is still the right choice when its description fits "
    "multi-step or fan-out work. "
    "When no mode is specified, dispatch a sub-agent in the background (non-blocking) only for long-running, "
    "independent work the user should not wait on; keep short or dependent work blocking. "
    "You are notified automatically when a background sub-agent finishes — do not repeatedly check "
    "whether it has completed. If background work is the only outstanding work, give the user a concise "
    "status and stop; do not call sleep, schedule a heartbeat, or re-dispatch the task just to wait for "
    "completion. When the background sub-agent finishes, its result is persisted and a completion "
    "follow-up wakes you automatically; if the user returns before that follow-up appears, use the "
    "conversation history and get_agent_progress "
    "to inspect status rather than assuming success. Continue non-overlapping work while the child runs. "
    "Zero active tasks does not prove completion: failed or cancelled required assignments remain unresolved "
    "until fulfilled or explicitly withdrawn. "
    "Before interrupting, use get_agent_progress. "
    "If you are a background sub-agent yourself, ending a turn while your own background children run keeps "
    "your task open: their results arrive as new input, and you continue until you give your final answer."
)

_MESSAGING_GUIDANCE = (
    "Use message_agent(recipient={'type': 'task', 'task_id': ...}, message=...) for new constraints or corrections. "
    "For a completed automatic task, it starts follow-up "
    "work with retained history; use the returned task_id for later messages and collect the required result before "
    "claiming completion. Respect explicit restrictions on new invocations; if they prohibit the follow-up, "
    "report the assignment as blocked."
)

_CANCEL_GUIDANCE = (
    "Cancel a task only if requested by the user, duplicate, obsolete, explicitly superseded, or clearly stalled: "
    "get_agent_progress shows stale: true or idle_seconds well beyond the expected duration of current_step. "
    "Do not redispatch a task while an active child is already handling it. A parent synthesis does not make "
    "an outstanding required child decision or result obsolete."
)


@prompt_block(
    category="core",
    description="How to dispatch and manage background sub-agents, shown only when background dispatch is available.",
    scope_key=_background_delegation_scope_key,
)
async def render(ctx: PromptContext | None = None) -> str:
    if not (get_tenant_id() and get_user_id() and get_internal_api_token()):
        raise PromptBlockEmpty()
    ctx = ctx or PromptContext.current(agent_name="MainAgent")
    if ctx.available_tool_names is None:
        from framework.registry import tool_registry

        effective_tool_names = {tool.name for tool in await tool_registry.get_effective_tools_for_agent(ctx.agent_name)}
        if _DELEGATION_TOOL not in effective_tool_names:
            raise PromptBlockEmpty()
    if not tools_available(_DELEGATION_TOOL):
        raise SkipPromptBlockCache("", reason=f"{_DELEGATION_TOOL} unavailable")
    parts = [_BASE_GUIDANCE]
    if tools_available(_MESSAGING_TOOL):
        parts.append(_MESSAGING_GUIDANCE)
    if tools_available(_CANCEL_TOOL):
        parts.append(_CANCEL_GUIDANCE)
    return " ".join(parts)
