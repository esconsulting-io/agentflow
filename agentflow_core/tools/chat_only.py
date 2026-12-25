"""Which tools a chat-only member's turn may use (``AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS``, docs/chat-only-members.md)."""

from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.identity.authorization import principal_is_chat_only
from agentflow_core.tenant_scope import CURRENT_TENANT
from agentflow_core.tool_catalog import SYSTEM_TOOL_SOURCE

# Bundled tools that read or write only the caller's conversation, or read what an admin already gave the agent.
# A bundled or extension tool that is not listed is refused, so a new tool starts out refused. Never list one that
# fetches an address from its arguments, calls a service billed outside the LLM budget, changes configuration,
# memory or the wiki, or starts unattended work.
CHAT_ONLY_SYSTEM_TOOLS = frozenset(
    {
        "ask_question",
        "calculator",
        "edit_file",
        "forecast_timeseries",
        "get_agent_progress",
        "get_cached_result",
        "get_mention_context",
        "interact_artifact",
        "list_models",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "message_agent",
        "message_parent",
        "planning",
        "python_analysis",
        "python_stats",
        "read_artifact",
        "read_attachment",
        "read_conversation",
        "read_kb_document",
        "recall_memory",
        "retrieval",
        "search_attachment_text",
        "search_attachments",
        "search_current_conversation",
        "search_past_conversations",
        "stop_agent",
        "update_artifact",
        "view_file",
        "wait_for_event",
        "write_file",
    }
)


def chat_only_tool_limit_applies() -> bool:
    """Whether the current run acts for a chat-only member; a run with no bound principal counts as one."""
    principal = get_auth_principal()
    if principal is None:
        return CURRENT_TENANT.get() in settings.AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS
    return principal_is_chat_only(principal)


def chat_only_tool_is_allowed(name: str, source: str) -> bool:
    """Custom, toolkit and MCP tools reach an agent only when an admin assigns them, so they stay available."""
    return source != SYSTEM_TOOL_SOURCE or name in CHAT_ONLY_SYSTEM_TOOLS


def require_chat_only_tool_allowed(name: str, source: str, *, call_id: str | None) -> None:
    if chat_only_tool_limit_applies() and not chat_only_tool_is_allowed(name, source):
        raise ToolExecutionError(
            message=f"Tool '{name}' is not available to chat-only members.",
            tool_name=name,
            execution_id=call_id,
            is_retryable=False,
            error_type="TOOL_UNAVAILABLE_TO_CHAT_ONLY_MEMBER",
        )
