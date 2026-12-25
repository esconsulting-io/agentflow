"""Google Drive through the platform Google OAuth client, with the non-restricted ``drive.file`` scope.

``drive.file`` reaches only the files a member has opened with this app, which they choose in the Google Picker.
A grant is per member and Cloud project, not per token, so the app opens the Picker with its own short-lived
browser token from Google Identity Services (same client id) and the stored connection then reads the picked
files; the connection's token never reaches the browser. The app gets the Picker's client id, Cloud project
number (``app_id``) and browser API key (``developer_key``) from ``GET /connections/providers``.

Operator settings, all required when the provider is enabled:

* ``CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID`` / ``CONNECTIONS_GOOGLE_DRIVE_CLIENT_SECRET``: the platform OAuth web client,
  with AgentFlow's ``CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL`` as an authorized redirect URI and the app's origin as
  an authorized JavaScript origin (for the Picker token).
* ``CONNECTIONS_GOOGLE_DRIVE_PICKER_APP_ID``: the Cloud project number that owns the client.
* ``CONNECTIONS_GOOGLE_DRIVE_PICKER_DEVELOPER_KEY``: a browser API key restricted to the Picker API and the app's
  origins. It is not a secret.
"""

from __future__ import annotations

from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.provider_catalog.connections import (
    ConnectionAccountIdentity,
    ConnectionCapability,
    ConnectionProviderSpec,
    ConnectionPublicSetting,
    ConnectionRateLimitPolicy,
    OAuthProviderClient,
)
from agentflow_core.provider_catalog.integrations import IntegrationManifest, IntegrationToolBinding

DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"

PROVIDER = IntegrationManifest(
    provider_id="google_drive",
    display_name="Google Drive",
    category="documents",
    description="Search and read the Google Drive files you choose to share with your agents.",
    summary="find and read files you select",
    topic="documents",
    keywords=("documents", "files", "decks", "spreadsheets", "plans"),
    service="google_drive",
    capability_labels=("Find and read files you select",),
    auth_scheme="oauth_authorization_code",
    fields=(),
    docs_url="https://developers.google.com/drive/api/guides/api-specific-auth",
    probe=None,
    capabilities=("drive.files.read",),
    tool_bindings=(
        IntegrationToolBinding(tool_name="search_google_drive_files", agent_name=MAIN_AGENT_NAME),
        IntegrationToolBinding(tool_name="read_google_drive_file", agent_name=MAIN_AGENT_NAME),
    ),
    credential_mode="connection",
    connection=ConnectionProviderSpec(
        icon="google_drive",
        auth_methods=("oauth2_authorization_code",),
        ownership=("user",),
        api_base_urls=(DRIVE_API_BASE, "https://openidconnect.googleapis.com/v1/userinfo"),
        capabilities=(
            # drive.file also permits writing the chosen files; the tools bound to this capability only read.
            ConnectionCapability(name="drive.files.read", scopes=(DRIVE_FILE_SCOPE,), operation="read"),
        ),
        oauth=OAuthProviderClient(
            issuer="https://accounts.google.com",
            authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            token_endpoint="https://oauth2.googleapis.com/token",
            revocation_endpoint="https://oauth2.googleapis.com/revoke",
            client_id_env="CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID",
            client_secret_env="CONNECTIONS_GOOGLE_DRIVE_CLIENT_SECRET",
            token_endpoint_auth_method="client_secret_post",
            access_model="oauth_scopes",
            token_request_format="form",
            reauth_error_codes=(),
            # Google returns the email scope as its full URL, so it is requested that way.
            base_scopes=("openid", "https://www.googleapis.com/auth/userinfo.email"),
            authorization_params=(("access_type", "offline"), ("prompt", "consent")),
        ),
        account_identity=ConnectionAccountIdentity(
            url="https://openidconnect.googleapis.com/v1/userinfo", id_field="sub", label_field="email"
        ),
        request_headers=(),
        rate_limit=ConnectionRateLimitPolicy(
            max_retries=3, max_wait_seconds=16.0, quota_remaining_header=None, quota_reset_header=None
        ),
        public_settings=(
            ConnectionPublicSetting(name="picker_client_id", env="CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID"),
            ConnectionPublicSetting(name="picker_app_id", env="CONNECTIONS_GOOGLE_DRIVE_PICKER_APP_ID"),
            ConnectionPublicSetting(name="picker_developer_key", env="CONNECTIONS_GOOGLE_DRIVE_PICKER_DEVELOPER_KEY"),
        ),
    ),
)
