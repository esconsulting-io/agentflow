# MCP OAuth — Client Integration Guide

AgentFlow supports OAuth 2.1 (authorization code + PKCE) for MCP servers. This guide is the contract
for any client embedding the flow, whether a web UI, an SDK, or direct REST consumers. The backend owns discovery, PKCE, the token exchange on its own callback,
storage, and refresh; the client opens the authorization URL, completes the flow from its own completion page as
the signed-in user, and polls the flow status.

## Credential ownership

An MCP server's `auth_type` fixes who owns its credentials: `oauth` servers take one user-owned
grant per user (`credential_scope="user"`), `static_headers` servers take one tenant credential, and
`none` servers take no credential. `allowed_credential_scopes` and `default_credential_scope` on the
server are derived from `auth_type`. Resolution at call time is deterministic — there is no silent
fallback between scopes.

## The flow (client's view)

```
client                          agentflow                             third-party auth server
  |  POST .../oauth-flows         |                                         |
  |  {completion_url}             |  discovery + DCR + PKCE + signed state  |
  |------------------------------>|                                         |
  |  {authorization_url, flow_id} |                                         |
  |<------------------------------|                                         |
  |  open authorization_url (popup) -------------------------------------->|
  |                               |                       user consents     |
  |                               |  GET /mcp/oauth/callback <--------------|
  |  completion page <------------|  hands code + flow id to the app        |
  |  POST .../oauth-flows/{flow_id}/complete {code}  (signed-in user)       |
  |------------------------------>|  initiator check, token exchange,       |
  |                               |  tool projection                        |
  |  GET .../oauth-flows/{flow_id} (poll)                                   |
  |------------------------------>|                                         |
  |  {status: completed}          |                                         |
  |<------------------------------|                                         |
```

1. `POST /api/v1/mcp-servers/{mcp_server_id}/oauth-flows` as the connecting user with
   `{"completion_url": "https://app.example.com/mcp/oauth/complete"}`. The completion URL is an app page; its
   origin must be in `MCP_OAUTH_COMPLETION_ORIGINS` (`422 mcp_oauth_completion_url_invalid` otherwise; `503
   mcp_oauth_not_configured` when the setting is empty). Returns
   `201 {"authorization_url", "flow_id", "expires_at"}`; the flow lives 10 minutes. The server must be
   available (`409 mcp_server_unavailable` otherwise) and use OAuth (`409 mcp_server_not_oauth`).
2. Open `authorization_url`. The provider redirects to AgentFlow's fixed callback
   (`MCP_OAUTH_PUBLIC_CALLBACK_URL`, served at `GET /api/v1/mcp/oauth/callback`). The callback is
   unauthenticated and never accepts a grant. It hands `mcp_server_id`, `flow_id` and `code` to the app:
   - when the callback window has an opener, it posts
     `{"type": "agentflow.mcp_oauth.callback", "mcp_server_id", "flow_id", "code"}` to the opener, restricted to
     the completion URL's origin, then closes;
   - otherwise it navigates to `completion_url#mcp_server_id=…&flow_id=…&code=…`. The fragment is never sent to
     servers or in referrers.
3. The app, signed in, calls `POST /api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete` with
   `{"code"}`. AgentFlow accepts the grant only when the caller is the user who started the flow
   (`403 permission_denied` otherwise, leaving the flow pending), consumes the state once
   (`409 mcp_oauth_flow_not_pending` for a completed or failed flow), exchanges the code and returns
   `{"status": "completed"}`. A failed exchange returns `422 mcp_oauth_failed` and fails the flow. A callback
   opened by anyone other than the initiating user therefore cannot store a grant.
4. Poll `GET /api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}` until `status` is `completed`
   or `failed`. Only the initiating user can read the flow.

Users can inspect their own grant via `GET /api/v1/mcp-servers/{mcp_server_id}/credentials/self`
(returns a 0-or-1-item list) and revoke it with
`DELETE /api/v1/mcp-servers/{mcp_server_id}/credentials/{credential_id}`.

## Re-authorization contract

When a grant dies (refresh token revoked/expired, or the MCP server returns 401), the credential
flips to `status="needs_reauth"` and surfaces consistently:

- **HTTP surfaces** (including `POST /api/v1/mcp-servers/{mcp_server_id}/test`) return **409** from the
  app-level handler with the API error body
  `{"code": "mcp_reauth_required", "message": "...", "details": {"mcp_server_id", "credential_scope"}}`.
- **Agent/tool surfaces**: tool failures carry `error_type="MCP_REAUTH_REQUIRED"` with
  `details.server_id` / `details.credential_scope`, non-retryable.
- **Credential listings**: `McpCredential.needs_reauth` is a derived boolean for rendering
  re-connect CTAs without string-matching `status`.

Re-authorizing is running the flow again — it replaces the user's grant in place.

## Deployment configuration

- `MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS` — comma-separated origins permitted as the provider `redirect_uri`
  (AgentFlow's own callback origin).
  Exact origins are supported, along with HTTPS single-label wildcards such as
  `https://*.preview.example.com`; that pattern matches `https://tenant.preview.example.com` but
  not the apex domain, nested subdomains, or origins with explicit ports. HTTPS is required except
  for exact `localhost`/`127.0.0.1`/`::1` origins. Empty = flow disabled (starting a flow returns 503).
- `MCP_OAUTH_COMPLETION_ORIGINS` — comma-separated app origins whose completion pages may receive the
  provider code from the callback, with the same exact/wildcard rules. Keep it to trusted app origins: a
  page on a listed origin receives codes for flows started there. Empty = flow disabled (503).
- CORS: client origins outside the default regex need `CORS_ALLOWED_ORIGINS` (exact CSV) or
  `CORS_ALLOWED_ORIGIN_REGEX` (full replacement). Apps that proxy AgentFlow through their own
  backend/worker (the `agentflow-chat` pattern) don't need CORS changes.
- `MCP_OAUTH_STATE_SIGNING_SECRET` — dedicated secret for direct-callback tenant-routing state.
  AgentFlow derives a separate per-tenant signing key from this secret. If omitted, it first
  derives a domain-separated master from `ENCRYPTION_KEY`; it never reuses the raw encryption
  key as an HMAC key.
- Token refresh tuning: `MCP_TOKEN_REFRESH_WORKER_ENABLED` (default true),
  `MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS` (120), `MCP_TOKEN_REFRESH_LEAD_SECONDS` (600).
  Both this enable flag and `MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED` accept case-insensitive
  true/false, 1/0, yes/no and on/off (surrounding whitespace is allowed). Unset or blank uses the
  default true; other values fail startup rather than silently disabling credential/catalog maintenance.
- Servers that don't support RFC 7591 dynamic client registration need the pre-registered client
  configured on the MCP server record (`oauth_issuer`, `oauth_client_id`, write-only
  `oauth_client_secret`, optional `oauth_scopes`).
- Set `oauth_resource` on an OAuth MCP server when its provider requires a resource indicator different from the
  MCP endpoint URL. The value must be an HTTPS URL. Leaving it unset, or clearing it with `null`, uses the
  MCP endpoint URL. Changing the effective indicator through this setting requires reconnecting that server.
  Authorization, code exchange, and refresh all use the indicator selected when the grant was created.

## Principal requirements

The flow is human-driven: starting and polling a flow require a user principal, and the flow is
bound to that user. MCP server *management* routes (create, update, delete, test, import, tenant
credentials) require a tenant admin; M2M tokens used for them also need the `tools:write` scope,
which agentflow-auth does not grant by role — it must be added to the OAuth client's `allowedScopes`.
