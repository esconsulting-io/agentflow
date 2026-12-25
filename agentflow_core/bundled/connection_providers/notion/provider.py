"""Notion through the platform public Notion integration, read-only.

A Notion integration's capabilities are fixed in its settings, not requested as scopes. Configure the platform
public integration with "Read content" only (no insert or update content, no comment capabilities, user
information without email), with ``CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL`` as its redirect URI. When connecting,
the member chooses which pages the integration may read; tools see only those pages and their children.

Notion's token endpoint takes a JSON body with HTTP Basic client authentication. Notion has no RFC 7009
revocation endpoint, so disconnecting deletes the stored token and the member removes the integration from their
Notion workspace's connections settings.

Operator settings, required when the provider is enabled: ``CONNECTIONS_NOTION_CLIENT_ID`` and
``CONNECTIONS_NOTION_CLIENT_SECRET`` (the public integration's OAuth client id and secret).
"""

from __future__ import annotations

from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.provider_catalog.connections import (
    ConnectionAccountIdentity,
    ConnectionCapability,
    ConnectionProviderSpec,
    ConnectionRateLimitPolicy,
    OAuthProviderClient,
)
from agentflow_core.provider_catalog.integrations import IntegrationManifest, IntegrationToolBinding

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"

PROVIDER = IntegrationManifest(
    provider_id="notion",
    display_name="Notion",
    category="documents",
    description="Search and read the Notion pages and databases you share with AgentFlow.",
    summary="search and read workspace pages",
    topic="documents",
    keywords=("documents", "pages", "notes", "plans", "wiki"),
    service="notion",
    capability_labels=("Search and read workspace pages",),
    auth_scheme="oauth_authorization_code",
    fields=(),
    docs_url="https://developers.notion.com/docs/authorization",
    probe=None,
    capabilities=("content.read",),
    tool_bindings=tuple(
        IntegrationToolBinding(tool_name=tool_name, agent_name=MAIN_AGENT_NAME)
        for tool_name in ("search_notion", "read_notion_page", "query_notion_database")
    ),
    credential_mode="connection",
    connection=ConnectionProviderSpec(
        icon="document_text",
        auth_methods=("oauth2_authorization_code",),
        ownership=("user",),
        api_base_urls=(NOTION_API_BASE,),
        capabilities=(ConnectionCapability(name="content.read", scopes=(), operation="read"),),
        oauth=OAuthProviderClient(
            issuer="https://api.notion.com",
            authorization_endpoint=f"{NOTION_API_BASE}/oauth/authorize",
            token_endpoint=f"{NOTION_API_BASE}/oauth/token",
            revocation_endpoint=None,
            client_id_env="CONNECTIONS_NOTION_CLIENT_ID",
            client_secret_env="CONNECTIONS_NOTION_CLIENT_SECRET",
            token_endpoint_auth_method="client_secret_basic",
            access_model="app_permissions",
            token_request_format="json",
            reauth_error_codes=(),
            authorization_params=(("owner", "user"),),
        ),
        # The token's bot user; one per member and workspace, labelled with the workspace's name.
        account_identity=ConnectionAccountIdentity(
            url=f"{NOTION_API_BASE}/users/me", id_field="id", label_field="bot.workspace_name"
        ),
        request_headers=(("Notion-Version", NOTION_API_VERSION),),
        rate_limit=ConnectionRateLimitPolicy(
            max_retries=3, max_wait_seconds=10.0, quota_remaining_header=None, quota_reset_header=None
        ),
        public_settings=(),
    ),
)
