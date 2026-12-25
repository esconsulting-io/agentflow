"""Conversation deep links shared by prompts and transport UIs."""

import re
from urllib.parse import quote

from agentflow_core.config.settings import WEB_BASE_URL_TENANT_PLACEHOLDER

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def conversation_url(web_base_url: str, conversation_id: str, *, tenant_id: str | None) -> str:
    if WEB_BASE_URL_TENANT_PLACEHOLDER in web_base_url:
        if not tenant_id or _DNS_LABEL.fullmatch(tenant_id) is None:
            raise RuntimeError("AGENTFLOW_WEB_BASE_URL requires a tenant context containing one lowercase DNS label")
        web_base_url = web_base_url.replace(WEB_BASE_URL_TENANT_PLACEHOLDER, tenant_id)
    return f"{web_base_url}/agent/c/{quote(conversation_id, safe='')}"
