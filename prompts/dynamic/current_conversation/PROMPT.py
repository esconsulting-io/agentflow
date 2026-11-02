"""Deep link to the conversation the agent is running in, for sharing.

The URL is a pure function of the deployment web origin
(``AGENTFLOW_WEB_BASE_URL`` -> ``settings.WEB_BASE_URL``) and the bound
conversation id, so it is rendered into the prompt instead of fetched by a
tool call. Like the retired tool, it is a default for every agent (no
``agents=`` targeting), including extension-registered agents, and tenant
admins deselect it per agent. The cache is keyed by conversation id; the block sorts last in the
conversation-context lane so the per-conversation line follows every
tenant- and user-stable system segment and leaves their provider prompt
caches intact across conversations.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from config import settings
from config.settings import WEB_BASE_URL_TENANT_PLACEHOLDER
from framework.context.tool_context import get_conversation_id, get_tenant_id
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

_NOT_CONFIGURED = (
    "<current_conversation>Conversation links are not configured in this deployment; "
    "do not invent one.</current_conversation>"
)
_GUIDANCE = (
    "Use this when the user asks for a link to this conversation. It is not public: recipients must sign in and "
    "already have viewer access. Format it for the destination: Slack <url|label> (replace | in the label), "
    'Markdown [label](url) (escape [ and ]), HTML <a href="url">label</a> (HTML-escape the label). '
    "Past conversations have no link."
)


def _conversation_scope_key() -> str:
    return get_conversation_id() or ""


def web_base_url_for_tenant(web_base_url: str) -> str:
    """Fill the configured origin's tenant label from authenticated runtime context, never from arguments."""
    if WEB_BASE_URL_TENANT_PLACEHOLDER not in web_base_url:
        return web_base_url
    tenant = get_tenant_id()
    if not tenant or _DNS_LABEL.fullmatch(tenant) is None:
        raise RuntimeError("AGENTFLOW_WEB_BASE_URL requires a tenant context containing one lowercase DNS label")
    return web_base_url.replace(WEB_BASE_URL_TENANT_PLACEHOLDER, tenant)


@prompt_block(
    scope="conversation",
    configurable=True,
    category="context",
    order=20_000,
    ttl=3600,
    cache_scope="tenant",
    agent_cache_scope="shared",
    scope_key=_conversation_scope_key,
    description="Deep link to the current conversation for sharing.",
)
async def render() -> str:
    conversation_id = get_conversation_id()
    if conversation_id is None:
        raise PromptBlockEmpty()
    web_base_url = settings.WEB_BASE_URL
    if web_base_url is None:
        return _NOT_CONFIGURED
    url = f"{web_base_url_for_tenant(web_base_url)}/agent/c/{quote(conversation_id, safe='')}"
    return f"<current_conversation>\nurl: {url}\n{_GUIDANCE}\n</current_conversation>"
