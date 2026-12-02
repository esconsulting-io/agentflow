# Agent MCP servers

Status: implemented. `AGENT_MCP_SERVER_ENABLED` controls availability; its code default is off, and deployment
configuration is authoritative.

## What it does

An admin can expose an AgentFlow agent as a remote MCP server. MCP clients such as Claude Code, Claude Desktop and
claude.ai connect to it, sign in in the browser with their normal Syncly login, and get tools over that agent's own
material, plus (when the admin enables it) the agent itself:

| Tool | Returns | Backed by |
|---|---|---|
| `get_prompt` (also the MCP prompt `agent-system-prompt`) | The agent's system prompt as rendered for the caller | context-block builder |
| `list_skills`, `get_skill` | The agent's assigned skills and their files | `load_skill` |
| `list_knowledgebases` | KBs the agent can read, filtered by what the caller may read | `retrieval` KB policy |
| `search_knowledgebase`, `read_knowledgebase_document` | Passages with `kb://` sources, then the full document | `retrieval`, `read_kb_document` |
| `ask_agent` (opt-in), `get_agent_run` | A full agent turn, as the signed-in user; can create and change records | SPA chat pipeline |

The read tools run the agent's own tool through an explicit `ToolRuntimeContext`, so access rules never drift from
the agent.

### `ask_agent`

`ask_agent` runs one turn through the same pipeline as SPA chat (`_chat_with_agent_impl`), so the agent uses all of
its tools, can write, spends budget, and records a normal conversation the user can open in the SPA. An admin must
add it to the exposure's `enabled_tools`; the consent page then states that the agent will act as the user.

- **Acts as the user.** Auth0 login requests `offline_access`, and every connection stores the user's Auth0 refresh
  token on its grant, encrypted with `ENCRYPTION_KEY`. Each MCP token issuance and agent run mints a fresh
  Auth0 access token (audience = the Syncly API) from it, verifies it with the normal user verifier, checks it is the
  grant's user and tenant. Agent runs pass the resulting Auth0 token as their bearer. Syncly tools therefore reach
  the Syncly API with the user's own token: their record permissions and their audit identity, exactly as in SPA chat. Auth0 rotation is
  persisted under a grant row lock that covers the provider refresh and credential write across API replicas;
  a permanent Auth0 rejection drops the stored token and tells the user to reconnect, while a temporary outage
  preserves it. Revoking the grant clears it (and `/oauth/revoke` also revokes it at Auth0). The MCP access token
  is still never forwarded.
- **Unfinished retries preserve identity.** Runs live in `agent_mcp_runs`, keyed by grant plus a hash of
  (conversation, message, optional `request_id`). A repeated identical call reuses an unfinished run regardless of
  age: a stale timestamp cannot prove that its side effects stopped. Completed results are reused for 15 minutes
  after completion. A new `request_id` deliberately starts a different turn; failed runs can also be retried. The
  run id is the chat `message_id`, so core's per-message dedupe agrees. An advisory lock serializes concurrent
  identical requests.
- **Outlives one call.** The turn runs detached from the HTTP request. `ask_agent` waits up to 45 s; a slower turn
  returns `status: running` and a `run_id`, and `get_agent_run` returns the recorded result from any API instance.
  A run still `running` after 30 minutes reports uncertain completion. It may still be running: inspect the
  conversation before deliberately retrying with a new `request_id`. A repeated request never automatically
  replaces that unfinished run.
- **No approval prompts.** MCP clients cannot answer them mid-turn, so the turn runs non-interactive (a server-only
  flag on the chat request that no JSON body can set) and steps that need approval are declined.

### Current authorization and token lifetime

Both authorization-code redemption and MCP refresh-token exchange verify a newly issued Auth0 access token,
require the same subject and tenant, and replace the grant's permission snapshot with its verified permission
claims before minting an MCP token. Read-only connections retain an encrypted upstream session too; a missing or
permanently rejected session requires reconnection. Provider or identity-verifier outages return retryable
`503 temporarily_unavailable`, preserve the client's code/refresh token, and retain any rotated upstream credential.

Already issued MCP access tokens keep their configured lifetime (15 minutes by default). Demotion and upstream
session revocation prevent renewed authority; they do not retrospectively invalidate an existing signed JWT before
its expiry. Revoking the MCP grant itself or disabling its exposure still rejects requests immediately. No upstream
network call is added to MCP read requests.

## URLs

Each exposure has an opaque `public_id` (`agx_` + 22 URL-safe characters) minted when it is created:

```
{AGENT_MCP_PUBLIC_BASE_URL}/mcp/x/{public_id}                                   MCP endpoint (stateless Streamable HTTP)
{AGENT_MCP_PUBLIC_BASE_URL}/.well-known/oauth-protected-resource/mcp/x/{public_id}   RFC 9728 metadata
```

- One URL per agent, so a client can enable an agent per project (Claude Code `.mcp.json`, claude.ai per chat).
- No tenant in the URL. The tenant comes from the verified access token. Built-in agent IDs repeat across tenants,
  which is why the URL uses the exposure ID instead of the agent ID.
- Unauthenticated requests never touch a database, so nothing reveals whether an exposure exists. After the token is
  verified, a revoked grant or a disabled or re-created exposure is a 401 `invalid_token`, so the client re-authorizes
  and the authorize page explains why; an agent the user can no longer load is a 404.
- Reconfiguring an exposure keeps its URL; deleting and re-creating it mints a new one and invalidates every grant.

## Authorization

AgentFlow is the OAuth 2.1 authorization server for these URLs (issuer = `AGENT_MCP_PUBLIC_BASE_URL`). Claude
requires each server URL's `resource` to match exactly, so every exposure needs its own token audience; minting
those here keeps all per-agent state in the tenant database. Auth0 is only the upstream login and holds one
first-party web client, nothing per agent.

```
Claude                 AgentFlow (/oauth)                                   Auth0 (Syncly tenant)
 | POST /mcp/x/agx_… -> 401 WWW-Authenticate: resource_metadata=…
 | GET PRM + /.well-known/oauth-authorization-server
 | GET /oauth/authorize?client_id=<CIMD URL>&redirect_uri&code_challenge(S256)&resource&state
 |                      validate client + redirect URI, sign transaction ticket, set binding cookie
 |                      302 -> /authorize (audience = Syncly API, state = ticket) -------->| Universal Login
 |                      <------------------------ /oauth/callback/auth0?code&state --------| post-login Action sets tenant claim
 |                      exchange code, verify the Auth0 token with the normal user verifier,
 |                      load the exposure in that tenant, check the user may use the agent
 |                      consent page  [Allow] -> POST /oauth/consent -> grant row + one-time code
 |<-------------------- 303 redirect_uri?code&state&iss
 | POST /oauth/token (code + code_verifier) -> access token (15 min) + rotating refresh token
```

- **Clients:** Client ID Metadata Documents (Claude Code and claude.ai publish one), fetched with SSRF guards and
  cached for 5 minutes. Stateless dynamic registration (`/oauth/register`) is kept for older clients; its client
  names are shown as unverified. Redirect URIs must be registered by the client and allowed by policy: loopback on any
  port, or an exact entry of `AGENT_MCP_ALLOWED_REDIRECT_URIS` (the Claude callbacks by default).
- **Consent:** a per-client consent page is mandatory because one Auth0 client fronts every MCP client.
  Transaction and consent tickets are short-lived (10 min) HS256 tickets bound to an HttpOnly browser cookie.
- **Access tokens:** HS256 JWTs (`typ: at+jwt`) signed with `AGENT_MCP_TOKEN_SECRET`, `aud` = the exact MCP URL,
  15 minutes. They carry the tenant, grant ID and an identity snapshot (sub, email, name, permissions). REST routes
  never trust this issuer or algorithm, and the MCP bearer is never forwarded downstream.
- **Refresh tokens and codes:** opaque `<tenant>.<random + HMAC>` values stored only as SHA-256 hashes in
  `agent_mcp_grants`. Codes are single-use (60 s). Refresh tokens rotate; replaying a rotated one revokes the grant.
- **Revocation:** every MCP request re-reads the exposure and grant in one query, so disabling an exposure, deleting
  it, or revoking a grant (`/oauth/revoke`) takes effect on the next call.

## Data

Migration `0375_agent_mcp_exposures` creates three tenant tables and changes nothing else:

- `agent_mcp_exposures`: `agent_id` (PK, FK agents), `public_id` (unique), `enabled`, `enabled_tools`,
  `server_name`, `instructions`, audit columns.
- `agent_mcp_grants`: one row per approved client connection: user snapshot, client, redirect URI, scope, hashed
  code/refresh tokens, expiry, `revoked_at`, and the encrypted upstream Auth0 refresh token (only for `ask_agent`).
- `agent_mcp_runs`: one row per `ask_agent` turn: grant, request key, conversation, status, recorded result.

## Management API

`GET|PUT|DELETE /api/v1/agents/{agent_id}/mcp-server` (tenant admins, audit-logged). The response includes the URL and a
`claude mcp add --transport http <name> <url>` snippet.

## Settings

| Setting | Purpose |
|---|---|
| `AGENT_MCP_SERVER_ENABLED` | Mounts `/mcp/x`, `/oauth` and the well-known routes |
| `AGENT_MCP_PUBLIC_BASE_URL` | Canonical origin; issuer and resource URLs are built from it, never from `Host` |
| `AGENT_MCP_TOKEN_SECRET` | ≥ 32-byte HMAC key; rotating it invalidates all tokens |
| `AGENT_MCP_AUTH0_ISSUER`, `_CLIENT_ID`, `_CLIENT_SECRET`, `_AUDIENCE` | Upstream login client (Syncly API audience) |
| `AGENT_MCP_ALLOWED_REDIRECT_URIS` | Exact non-loopback redirect URIs |
| `AGENT_MCP_ALLOWED_ORIGINS` | Browser `Origin`s allowed on the MCP endpoint (DNS-rebinding guard) |
| `AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS`, `AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS` | 900 s and 30 days by default |
| `ENCRYPTION_KEY` (existing) | Required: encrypts stored upstream Auth0 refresh tokens |

Infrastructure: `SynclyUS/infrastructure` creates the Auth0 login client (authorization code + rotating refresh
tokens, 30-day idle / 90-day absolute) and the two secrets, and sets these values (enabled on dev-next, off on
prod-next).

## Not in this version

- Xplor: startup fails if `AGENT_MCP_SERVER_ENABLED` is set on a scoped installation (`RUNTIME_SCOPE_PARTITIONING_ENABLED`
  or a non-default runtime-auth / scope provider). Scoped runtime identity must come from the Xplor extension first.
- SPA toggle, install snippets and a connected-apps list built on `agent_mcp_grants`.


### Consent capability boundary

New grants record `agentflow:read` and, only when the consent page includes agent execution,
`agentflow:run` in the existing grant scope. Runtime discovery and calls intersect the token scope,
the persisted grant scope, and the current exposure. Adding `ask_agent` to an exposure therefore
requires fresh consent; a direct call without run consent returns HTTP 403 `insufficient_scope`
with `scope="agentflow:run"`. `get_agent_run` requires the same run consent.

Clients using the legacy `agentflow:mcp` authorization request continue to work: the consent page
resolves that request to the exposure's current read/run capabilities. Existing grants are migrated to the scopes matching the exposure at migration time:
read access, plus run access where `ask_agent` is currently enabled. Existing JWTs with
`agentflow:mcp` use that persisted snapshot, so existing connections retain their current
tools. Enabling execution afterward cannot widen a read-only migrated grant. Explicit `agentflow:read` requests never gain run authority even when it is exposed.
Consent lists only enabled capabilities, and refresh tokens are returned only for requests that
include `offline_access`. The upstream Auth0 session remains encrypted for current-authority checks.

Unfinished run cleanup uses renewable process-owned leases and completion fences; API startup never
fails another replica's live run. Expired leases become uncertain failures whose dedupe identities remain
while their grant is active. Checking the conversation and supplying a new request identity is required
before intentionally retrying an uncertain outcome. See `docs/mcp-agent-run-lifecycle.md` for retention,
rolling-upgrade and rollback behavior.


Signed-in users can inspect their own unrevoked connections with
`GET /api/v1/agent-mcp-connections?limit=50&offset=0` (maximum 100 per page),
and revoke one with `DELETE /api/v1/agent-mcp-connections/{grant_id}`.
Listing is one read-only joined query regardless of page size. Revocation is one atomic,
user-scoped update plus at most one upstream token-revocation request; it immediately
invalidates subsequent MCP access and refreshes. Foreign and missing grants both return 404.
Machine principals and runtime-session credentials cannot use these management endpoints.
