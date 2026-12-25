"""Tenant-cached, status-free directory for integration suggestions."""

from xml.sax.saxutils import escape

from agentflow_core.context.tool_context import get_tools
from agentflow_core.database.connection import get_database
from agentflow_core.prompts.block_registry import PromptContext, prompt_block
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.provider_catalog.directory import get_integration_directory
from agentflow_core.utils.db_session import session_scope


def _visibility_key() -> str:
    names = get_tools()
    return "enabled" if names is not None and "suggest_integrations" in names else "disabled"


@prompt_block(
    scope="conversation",
    configurable=True,
    category="context",
    order=250,
    ttl=300,
    cache_scope="tenant",
    agent_cache_scope="agent",
    scope_key=_visibility_key,
    description="Available integration services users can connect or add when the agent lacks tools.",
)
async def render(ctx: PromptContext) -> str:
    if ctx.available_tool_names is None or "suggest_integrations" not in ctx.available_tool_names:
        raise PromptBlockEmpty()
    # Boundary: the block registry calls the builder with its context only, so it reads in a session of its own.
    async with session_scope(await get_database(), None) as session:
        entries = await get_integration_directory(session)
    if not entries:
        raise PromptBlockEmpty()
    lines = [
        "<integration_directory>",
        "When a request needs an integration you lack, use suggest_integrations with an exact id below. "
        "Say one sentence; the card handles setup. Never ask for secrets in chat.",
    ]
    lines.extend(
        f"{escape(entry.entry_id)} | {escape(entry.display_name)} | {escape(entry.topic)} | {escape(entry.summary)}"
        for entry in entries
    )
    lines.append("</integration_directory>")
    return "\n".join(lines)
