# MCP OAuth — Client Integration Guide

AgentFlow supports OAuth 2.1 (authorization code + PKCE) for MCP servers. This guide is the contract
for any client embedding the flow — `agentflow-ui` hosts, apps built on `@useagentflow/sdk`, or
direct REST consumers. The backend owns discovery, PKCE, token exchange, storage, and refresh; the
client owns exactly two things: a button that opens the authorization URL, and a redirect landing
route that posts `code`/`state` back.

## Grant scopes

| Scope | Who consents | Who can start/complete | Shared with |
|---|---|---|---|
| `tenant` (default) | A tenant admin, once for the org | tenant-admin principals | every user and background job in the tenant |
| `user` | Each user individually | any user principal, bound to their own identity | only that user |

Per-server defaults come from `mcp_servers.default_credential_scope` / `allowed_credential_scopes`.
Resolution at call time is deterministic — there is no silent fallback between scopes.

## The flow (client's view)

```
client                    agentflow                        third-party auth server
  |  POST /oauth/start       |                                   |
  |------------------------->|  discovery + DCR + PKCE + state   |
  |  {authorization_url}     |                                   |
  |<-------------------------|                                   |
  |  open authorization_url (same tab or popup) ---------------->|
  |                          |                user consents      |
  |  redirect to redirect_uri?code=...&state=... <---------------|
  |  POST /oauth/exchange    |                                   |
  |------------------------->|  consume state + token exchange ->|
  |  McpCredentialResponse   |  credential persisted (encrypted) |
  |<-------------------------|                                   |
```

1. `POST /api/v1/mcp/servers/{server_id}/oauth/start` with `{"redirect_uri": "<your-app-callback-url>", "credential_scope": "tenant"|"user"}` (scope optional; defaults to the server's default). Returns `{"authorization_url", "state", "expires_at"}` — the state row lives 10 minutes.
2. Send the user to `authorization_url`. The `redirect_uri` must be a route **your app** serves.
3. Your callback route receives `?code=...&state=...`. POST them, authenticated as the same user who started the flow, to `POST /api/v1/mcp/servers/{server_id}/oauth/exchange` with `{"code", "state", "redirect_uri"}` (plus optional `"background_safe": true` for user-scope grants that should be usable by async/background runs). Returns the credential metadata.
4. The state is consume-once: a second exchange, an expired state, a different user, a different `redirect_uri`, or a mismatched scope all fail with 422.

Users can inspect their own grant via `GET /api/v1/mcp/servers/{server_id}/credentials/self`
(returns a 0-or-1-item list) and revoke it with the existing credential DELETE (owners may delete
their own user-scoped credential).

## Re-authorization contract

When a grant dies (refresh token revoked/expired, or the MCP server returns 401), the credential
flips to `status="needs_reauth"` and surfaces consistently:

- **HTTP surfaces** (discover/test, any endpoint hitting the dead grant) return **409** with a
  top-level machine-readable body produced by the app-level handler:

  ```json
  {
    "error": "mcp_reauth_required",
    "error_source": "agentflow",
    "error_category": "mcp_oauth",
    "retryable": false,
    "message": "<human-readable, scope-aware>",
    "server_id": "<uuid>",
    "credential_scope": "tenant" | "user"
  }
  ```

  When structured errors are enabled (production), the envelope additionally carries `code`
  (`"mcp_reauth_required"`), `request_id`, and a string `detail`. Branch on the top-level
  `error` field; render `message` (it already says *who* must act — "a tenant admin must
  re-authorize" vs "re-authorize").
- **Agent/tool surfaces**: tool failures carry `error_type="MCP_REAUTH_REQUIRED"` with
  `details.server_id` / `details.credential_scope`, non-retryable.
- **Credential listings**: `McpCredentialResponse.needs_reauth` is a derived boolean for rendering
  re-connect CTAs without string-matching `status`.

Route tenant-scope prompts to admins; user-scope prompts to the affected user. Re-authorizing is
simply running the start/exchange flow again — it replaces the credential in place.

## Deployment configuration

- `MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS` — comma-separated origins permitted as `redirect_uri`.
  Exact origins are supported, along with HTTPS single-label wildcards such as
  `https://*.next.syncly-dev.net`; that pattern matches `https://tenant.next.syncly-dev.net` but
  not the apex domain, nested subdomains, or origins with explicit ports. HTTPS is required except
  for exact `localhost`/`127.0.0.1`/`::1` origins. Empty = flow disabled with an explicit 422.
- CORS: client origins outside the default regex need `CORS_ALLOWED_ORIGINS` (exact CSV) or
  `CORS_ALLOWED_ORIGIN_REGEX` (full replacement). Apps that proxy AgentFlow through their own
  backend/worker (the `agentflow-chat` pattern) don't need CORS changes.
- `MCP_OAUTH_STATE_SIGNING_SECRET` — dedicated secret for direct-callback tenant-routing state.
  AgentFlow derives a separate per-tenant signing key from this secret. If omitted, it first
  derives a domain-separated master from `ENCRYPTION_KEY`; it never reuses the raw encryption
  key as an HMAC key.
- `REDIS_URL` — required for cross-origin popup launches. The provider authorization URL is held
  only under an opaque launch ID, expires after 10 minutes, and is atomically consumed on first
  read. It is not persisted in tenant tables or retained as authorization history.
- Token refresh tuning: `MCP_TOKEN_REFRESH_WORKER_ENABLED` (default true),
  `MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS` (120), `MCP_TOKEN_REFRESH_LEAD_SECONDS` (600).
- Servers that don't support RFC 7591 dynamic client registration need the pre-registered client
  configured on the MCP server record (`oauth_issuer`, `oauth_client_id`, write-only
  `oauth_client_secret`, optional `oauth_scopes`).

## Principal requirements

The interactive flow is human-driven: start/exchange bind the state to the initiating principal,
and the same principal must complete the exchange. Machine (M2M) principals therefore cannot
usefully drive the consent flow — a browser redirect lands authenticated as a human, and the
same-initiator check rejects the mismatch. For tenant-scope flows the initiating user must pass the
tenant-admin gate (`agentflow:admin` scope on agentflow-auth user-exchange tokens). M2M tokens used
for non-interactive MCP *management* endpoints still require the `tools:write` scope, which
agentflow-auth does not grant by role — it must be added to the OAuth client's `allowedScopes`.
