"""<Provider> through the platform <Provider> OAuth app, read-only.

To add a provider:

1. In ``agentflow_core/bundled/connection_providers/``, copy ``_template/`` to ``<provider_id>/``. The folder name is
   the provider id (lowercase snake_case) and must equal ``PROVIDER.provider_id``.
2. Fill in this manifest from the provider's OAuth and API documentation, and describe here how operators
   register the platform OAuth app (redirect URI ``CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL``, read-only access).
3. Write the tools in ``tools.py`` and list each one in ``tool_bindings``.
4. Enable it with ``AGENTFLOW_CONNECTION_PROVIDERS=<provider_id>`` and set the client settings named below;
   startup fails when an enabled provider's setting is missing.
5. Add integration tests that run the tools with only the provider's HTTP boundary faked
   (``tests/integration/connections/test_bundled_providers.py``).

Classify every capability: ``read``, ``write`` (changes the member's data) or ``egress`` (sends data outside the
workspace). Tools that require a write or egress capability declare that operation and their targets, and run under
execution safety (``framework.tools.execution_safety``).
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

API_BASE = "https://api.example.com/v1"

PROVIDER = IntegrationManifest(
    provider_id="example",
    display_name="Example",
    # A lowercase identifier grouping providers in the app, for example documents or engineering.
    category="documents",
    description="One sentence, shown to members, saying what agents can read with this account.",
    summary="read items you select",
    topic="tools",
    keywords=("items", "tools"),
    service="example",
    capability_labels=("Read selected items",),
    auth_scheme="oauth_authorization_code",
    fields=(),
    docs_url="https://developers.example.com/oauth",
    probe=None,
    # The capability names, in the same order as connection.capabilities.
    capabilities=("documents.read",),
    # Every tool in tools.py, and the agents that receive it by default.
    tool_bindings=(IntegrationToolBinding(tool_name="search_example_documents", agent_name=MAIN_AGENT_NAME),),
    credential_mode="connection",
    connection=ConnectionProviderSpec(
        # An exact key of the app's icon map (framework/ui_icon_contract.py).
        icon="document_text",
        auth_methods=("oauth2_authorization_code",),
        ownership=("user",),
        # Every URL a tool or the account identity request may call lies under one of these.
        api_base_urls=(API_BASE,),
        capabilities=(
            # oauth_scopes providers list the scopes a capability needs; app_permissions providers list none.
            ConnectionCapability(name="documents.read", scopes=("documents:read",), operation="read"),
        ),
        oauth=OAuthProviderClient(
            issuer="https://auth.example.com",
            authorization_endpoint="https://auth.example.com/oauth/authorize",
            token_endpoint="https://auth.example.com/oauth/token",
            # None when the provider has no RFC 7009 revocation endpoint.
            revocation_endpoint="https://auth.example.com/oauth/revoke",
            client_id_env="CONNECTIONS_EXAMPLE_CLIENT_ID",
            client_secret_env="CONNECTIONS_EXAMPLE_CLIENT_SECRET",
            token_endpoint_auth_method="client_secret_basic",
            # oauth_scopes: scopes are requested per capability. app_permissions: the app registration fixes access.
            access_model="oauth_scopes",
            # How token, refresh and revocation request bodies are encoded.
            token_request_format="form",
            # Provider error codes that, like invalid_grant, mean the member must reconnect.
            reauth_error_codes=(),
            # Scopes every grant needs, for example to read the account identity below.
            base_scopes=(),
            # Fixed extra authorization parameters, for example (("access_type", "offline"),).
            authorization_params=(),
        ),
        # Read with the new token after a grant: the account's stable id and the label members see.
        account_identity=ConnectionAccountIdentity(url=f"{API_BASE}/me", id_field="id", label_field="email"),
        # Sent with every API request, for example an API version header.
        request_headers=(),
        rate_limit=ConnectionRateLimitPolicy(
            max_retries=2, max_wait_seconds=10.0, quota_remaining_header=None, quota_reset_header=None
        ),
        # Non-secret settings the app needs for provider UI, as ConnectionPublicSetting(name=..., env=...).
        public_settings=(),
    ),
)
