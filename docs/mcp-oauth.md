# MCP OAuth — Client Integration Guide

AgentFlow supports OAuth 2.1 (authorization code + PKCE) for MCP servers. This guide is the contract
for any client embedding the flow, whether a web UI, an SDK, or direct REST consumers. The backend owns discovery, PKCE, the token exchange on its own callback,
storage, and refresh; the client opens the authorization URL, completes the flow from its own completion page as
the signed-in user, and polls the flow status.

## Credential ownership

An MCP server's `auth_type` fixes who owns its credentials: `oauth` servers take one user-owned
grant per user (`credential_scope="user"`), `static_headers` servers take one tenant credential, and
`none` servers take no credential. Ownership is derived from `auth_type`; the retired
`allowed_credential_scopes`, `default_credential_scope` and imported-tool scope-policy fields
are no longer accepted. Resolution at call time never falls back between scopes.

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
   origin must be in `MCP_OAUTH_COMPLETION_ORIGINS`, or the derived `AGENTFLOW_WEB_BASE_URL` origin
   (`422 mcp_oauth_completion_url_invalid` otherwise; `503 mcp_oauth_not_configured` when neither is configured). Returns
   `201 {"authorization_url", "flow_id", "expires_at"}`; the flow lives 10 minutes. The server must be
   available (`409 mcp_server_unavailable` otherwise) and use OAuth (`409 mcp_server_not_oauth`).
2. Open `authorization_url`. The provider redirects to AgentFlow's fixed callback
   (`MCP_OAUTH_PUBLIC_CALLBACK_URL` or the URL derived from `AGENT_MCP_PUBLIC_BASE_URL`, served at
   `GET /api/v1/mcp/oauth/callback`). The callback is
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
   `{"status": "completed"}` after the first user-specific discovery succeeds. Discovery has a
   ten-second deadline; a saved grant whose discovery is still pending returns `{"status": "pending"}`
   and the leased worker completes it. The client keeps polling instead of exchanging the code again.
   A failed exchange fails the flow. It returns `422 mcp_oauth_failed` when the provider refused the
   grant or answered with an invalid response. It returns `503 mcp_oauth_temporarily_unavailable` when the
   provider was unreachable, timed out or answered 5xx, or a service it needs was down: start the
   connection again in a moment. A callback
   opened by anyone other than the initiating user therefore cannot store a grant.
4. Poll `GET /api/v1/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}` until `status` is `completed`
   or `failed`. Only the initiating user can read the flow.

Users can inspect their own grant via `GET /api/v1/mcp-servers/{mcp_server_id}/credentials/self`
(returns a 0-or-1-item list) and revoke it with
`DELETE /api/v1/mcp-servers/{mcp_server_id}/credentials/{credential_id}`.
`GET /api/v1/mcp-connections` lists the signed-in member's available OAuth servers and their own
connection statuses without credentials. Existing own grants remain available for disconnect even
when the server is disabled or no longer assigned. Runtime-session credentials cannot manage these accounts.

## Re-authorization contract

On a runtime 401, a refreshable grant gets one locked refresh and one replay. A second 401 or
definitive `invalid_grant` marks it `status="needs_reauth"`. HTTP 401 is a pre-execution rejection;
ambiguous transport failures after dispatch never authorize replay. An insufficient-scope 403
returns `MCP_SCOPE_STEP_UP_REQUIRED` with the missing permissions. Reauthorization surfaces consistently:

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

### Scope selection and issuer validation

Catalog installation supplies its curated OAuth issuer/scopes. Reinstalling refreshes the
catalog's display name, description and icon and fills unset issuer/scopes; it preserves
configured connection settings, client credentials, endpoint, availability and nonempty
scopes. Custom and dynamically registered clients may configure scopes without a client ID.
Authorization requests use configured scopes, otherwise the resource's 401 challenge scope,
otherwise the provider's default; authorization-server `scopes_supported` never selects every
advertised permission. An explicit `scopes` string on OAuth start requests step-up consent
for the union of requested, configured/challenged and previously granted scopes.

Discovery checks the raw authorization-server metadata issuer against the selected issuer
and the protected-resource metadata resource against the configured MCP resource. The
callback compares a present `iss` exactly with the encrypted flow's expected issuer; it
requires `iss` when the server advertised support. Required callback validation is persisted
before the app receives the code and checked again before token exchange.

Refresh uses one PostgreSQL advisory transaction lock and the persisted grant fence; no Redis
lease, per-process fallback lock, or polling loop is required. A rejected runtime access token
gets one serialized refresh and one replay. HTTP 401 rejects
authorization before execution, so this replay also applies to write tools. A repeated 401 or
`invalid_grant` requires reconnecting. A 403 `insufficient_scope` challenge returns
`MCP_SCOPE_STEP_UP_REQUIRED` with `details.required_scopes` for explicit user consent.

Disconnect and server deletion acquire the same PostgreSQL advisory transaction lock as refresh,
then reread the final token snapshot and remove local credentials even when provider revocation fails.
Provider revocation runs after the local deletion commits, with refresh tokens before access tokens
when RFC 7009 metadata is available. Old
grants discover revocation metadata once per issuer; provider revocation concurrency is
limited to four. The response header `Mcp-Revocation-Status` reports `revoked`,
`not_supported`, or `failed`; failed revocation is also logged without credentials.

If explicit callback settings are absent, `AGENT_MCP_PUBLIC_BASE_URL` supplies the callback
origin and `/api/v1/mcp/oauth/callback` path. Explicit redirect-origin settings still constrain
it. If completion origins are absent, `AGENTFLOW_WEB_BASE_URL` supplies the SPA origin,
including its authenticated tenant substitution. Missing configuration returns a clear 503
when OAuth is requested. Explicit outbound OAuth settings are validated at process startup;
available installed OAuth servers require valid configuration during tenant pre-warm. Deployments
without installed MCP OAuth servers need not configure it, and explicit health/docs-only startup
remains available.

### Reusing OAuth clients

Pre-registered operator clients take precedence. If the authorization server advertises
`client_id_metadata_document_supported`, AgentFlow uses its public HTTPS
`/api/v1/mcp/oauth/client-metadata` document as a public client ID and performs no dynamic
registration. That document contains the configured callback URI and no client secret.

Other servers use dynamic registration. Registrations are encrypted in the tenant's
`mcp_registered_oauth_clients` table and shared across users of the same server, exact
issuer and callback URI. A PostgreSQL advisory transaction lock serializes first use.
An `invalid_client` response removes only the rejected registration, so the next connect
can register again; it cannot erase a newer concurrent registration. Deleting the MCP
server cascades its cached registrations. Existing credentials and pending authorization
flows survive the additive table migration.
