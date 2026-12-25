"""GitHub through the platform GitHub App's user authorization, read-only.

A GitHub App, not an OAuth App: OAuth Apps can reach private repositories only with the read-write ``repo`` scope,
while a GitHub App's permissions are fixed at registration. Register the platform app with read-only repository
permissions (Metadata, Contents, Issues, Pull requests: Read) and no write permission, with
``CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL`` as its callback URL and user-token expiration on. A member's token then
reads only repositories where the app is installed and the member has access.

GitHub reports refresh failures with HTTP 200 and ``error=bad_refresh_token``, which marks the connection for
reconnect. GitHub has no RFC 7009 revocation endpoint, so disconnecting deletes the stored token and the member
revokes the app's authorization in their GitHub settings.

Operator settings, required when the provider is enabled: ``CONNECTIONS_GITHUB_CLIENT_ID`` and
``CONNECTIONS_GITHUB_CLIENT_SECRET`` (the GitHub App's client id and a client secret).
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

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TOOL_NAMES = (
    "list_github_repositories",
    "search_github_issues",
    "get_github_issue",
    "get_github_pull_request",
    "search_github_code",
    "read_github_file",
)

PROVIDER = IntegrationManifest(
    provider_id="github",
    display_name="GitHub",
    category="engineering",
    description="Read the repositories, issues, pull requests and code you can access on GitHub.",
    summary="read repositories, issues, pull requests and code",
    topic="issues",
    keywords=("code", "repositories", "bugs", "tickets", "shipped", "pull requests"),
    service="github",
    capability_labels=("Read repositories, issues, pull requests and code",),
    auth_scheme="oauth_authorization_code",
    fields=(),
    docs_url="https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app",
    probe=None,
    capabilities=("repos.read",),
    tool_bindings=tuple(
        IntegrationToolBinding(tool_name=tool_name, agent_name=MAIN_AGENT_NAME) for tool_name in GITHUB_TOOL_NAMES
    ),
    credential_mode="connection",
    connection=ConnectionProviderSpec(
        icon="code_bracket",
        auth_methods=("oauth2_authorization_code",),
        ownership=("user",),
        api_base_urls=(GITHUB_API_BASE,),
        capabilities=(ConnectionCapability(name="repos.read", scopes=(), operation="read"),),
        oauth=OAuthProviderClient(
            issuer="https://github.com",
            authorization_endpoint="https://github.com/login/oauth/authorize",
            token_endpoint="https://github.com/login/oauth/access_token",
            revocation_endpoint=None,
            client_id_env="CONNECTIONS_GITHUB_CLIENT_ID",
            client_secret_env="CONNECTIONS_GITHUB_CLIENT_SECRET",
            token_endpoint_auth_method="client_secret_post",
            access_model="app_permissions",
            token_request_format="form",
            reauth_error_codes=("bad_refresh_token",),
        ),
        account_identity=ConnectionAccountIdentity(url=f"{GITHUB_API_BASE}/user", id_field="id", label_field="login"),
        request_headers=(("Accept", "application/vnd.github+json"), ("X-GitHub-Api-Version", "2022-11-28")),
        rate_limit=ConnectionRateLimitPolicy(
            max_retries=2,
            max_wait_seconds=30.0,
            quota_remaining_header="x-ratelimit-remaining",
            quota_reset_header="x-ratelimit-reset",
        ),
        public_settings=(),
    ),
)
