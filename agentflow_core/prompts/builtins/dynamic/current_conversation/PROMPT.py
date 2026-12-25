"""Deep link to the conversation the agent is running in, for sharing.

The URL is a pure function of the deployment web origin
(``AGENTFLOW_WEB_BASE_URL`` -> ``settings.WEB_BASE_URL``) and the bound
conversation id, so it is rendered into the prompt instead of fetched by a
tool call. It is a default for every agent (no
``agents=`` targeting), including extension-registered agents, and tenant
admins deselect it per agent. The cache is keyed by conversation id; the block sorts last in the
conversation-context lane so the per-conversation line follows every
tenant- and user-stable system segment and leaves their provider prompt
caches intact across conversations.
"""

from __future__ import annotations

from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import get_conversation_id, get_tenant_id
from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.utils.conversation_links import conversation_url

_NOT_CONFIGURED = "Conversation links are not configured in this deployment; do not invent one."
_GUIDANCE = (
    "Use this when the user asks for a link to this conversation. It is not public: recipients must sign in and "
    "already have viewer access. Format it for the destination: Slack <url|label> (replace | in the label), "
    'Markdown [label](url) (escape [ and ]), HTML <a href="url">label</a> (HTML-escape the label). '
    "Past conversations have no link."
)


def _conversation_scope_key() -> str:
    return get_conversation_id() or ""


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
    details = _NOT_CONFIGURED
    if web_base_url is not None:
        url = conversation_url(web_base_url, conversation_id, tenant_id=get_tenant_id())
        details = f"url: {url}\n{_GUIDANCE}"
    return f"<current_conversation>\nid: {conversation_id}\n{details}\n</current_conversation>"
