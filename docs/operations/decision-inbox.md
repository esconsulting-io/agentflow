# Operate the decision inbox

The [design record](../engineering/decision-inbox.md) describes tenant storage, ownership, limits and rollback.
The [user guide](../concepts/decision-inbox.mdx) covers answering and asking.

## Before enabling

1. Apply tenant migrations through `0522_decision_requests` or later. Confirm all web and worker replicas run a
   release with inbox support. Leave `DECISION_INBOX_ENABLED=false` during a rolling upgrade. Upgrade clients
   that strictly validate the connected apps list, including the Python SDK. An inbox entry has
   `resource_kind="inbox"` and a null `agent_id`. Existing agent entries keep their original shape.
2. Check the effective environment, including overrides. Use an unpartitioned installation with default runtime
   auth, scope resolver and scope directory providers. Keep the scope guard in place. Use an authenticated
   HTTPS origin with development sign-in bypass disabled. Never publish the local test stack.
3. For MCP, follow [Agent MCP sign-in](../authentication.md#agent-mcp-sign-in). Set `AGENT_MCP_SERVER_ENABLED=true`
   and set `AGENT_MCP_PUBLIC_BASE_URL` to the external origin. All replicas need the same signing secret and
   encryption key. The upstream confidential client must allow the login callback, issue refresh tokens and
   return access tokens accepted by AgentFlow for the same user and tenant. Use `/oauth/callback/oidc` or,
   for an existing legacy Auth0 deployment, keep `/oauth/callback/auth0` until the documented migration.
4. Check [Cursor's current client metadata](https://cursor.com/oauth/mcp-client.json). Append only the exact
   HTTPS callbacks you trust to `AGENT_MCP_ALLOWED_REDIRECT_URIS`. Preserve existing entries. The three cloud
   callbacks observed on 2 January 2027 were `https://www.cursor.com/agents/mcp/oauth/callback`,
   `https://www.cursor.com/bot/mcp/oauth/callback` and `https://grok.com/connectors-oauth-exchange-code/`.
   Keep the trailing slash. Native loopback HTTP callbacks already have a separate policy. Registration drops
   unsupported addresses such as `cursor://` and needs at least one permitted address.

## Test and enable

With the operator's authorization, set `DECISION_INBOX_ENABLED=true` on an isolated test installation first.
Restart its web and worker replicas. Keep client navigation disabled until its API is ready.

Connect Grok Bot to the public origin plus `/mcp/inbox` using Streamable HTTP and browser sign-in. Confirm consent
names the inbox. Ask for the list. Have the client create two harmless requests with different keys and save the
IDs. Select one option and type the other answer. Have the client read both IDs and summarize the results. Use
a chat question to check that the reply arrives once in the original open conversation. Repeat after access
token expiry and verify that disconnecting stops further reads. Record the client version, time, environment,
request IDs and results. Keep credentials, questions and answers out of diagnostics.

Enable the feature elsewhere only after this exercise passes and the owner authorizes rollout. Waiting external
requests do not expire. Closed requests and their retry keys are retained for 180 days. Chat history follows
conversation retention.

## Monitor the inbox

Track `decision_requests.events` by channel (`rest` or `mcp`) and outcome. Look for `created`, `answered`,
`skipped`, `withdrawn`, `refused` and `failed`. The corresponding log events start with `decision_request.`.
Check `decision_inbox.mcp.refused` by reason for sign-in failures and `decision_inbox.mcp.calls` by tool
and outcome for calls that reached the server. Keep request bodies, authorization headers, cookies and
OAuth query strings out of proxy logs.

If creation returns 429, check the limit of 30 new requests per minute and 500 waiting requests per person.
Retry with the same key and content after the rate window, or close unneeded requests to free capacity.
A 409 on creation means the key was already used with different content. A 409 on an answer means the
decision has already closed. Read the outcome before taking further action.

## Diagnose “0 tools”

- Check the URL and sign-in first. A POST to `/mcp/inbox` without a bearer token or an `Origin` header should
  return 401 with a `WWW-Authenticate` challenge. A browser origin outside `AGENT_MCP_ALLOWED_ORIGINS`
  receives 403 before authentication. The list defaults to empty. Allow only trusted browser origins.
  Check that the proxy forwards the authorization header and the challenge.
  Check that `/.well-known/oauth-protected-resource/mcp/inbox` names the exact public resource and
  `/.well-known/oauth-authorization-server` reports the expected issuer. A 404 suggests a missing route,
  wrong deployment or disabled flag.
- For a sign-in loop, compare the requested callback with the registered and allowed addresses. Check HTTPS,
  cookies, the upstream API audience, offline access and PKCE S256. The public client uses
  `token_endpoint_auth_method=none`. Request `agentflow:inbox offline_access` for renewal. An agent
  bearer token cannot be reused. Check clock skew and signing configuration across replicas.
- For a working connection without a card, verify MCP Apps support, the card resource MIME type
  `text/html;profile=mcp-app` and delivery of tool result metadata to the app. A stale card can be replaced
  by asking for the list again. Never forward app metadata to the model or paste it into logs.

## Disconnect or roll back

Use [connected apps](../concepts/mcp-servers.mdx#manage-and-revoke-connected-external-mcp-apps) as the signed-in
owner. Find the matching client and inbox grant. Delete that grant and verify the old token receives 401.
Revoking one connection leaves separate agent connections intact.

To roll back the feature, hide client navigation, disable `DECISION_INBOX_ENABLED` and restart all replicas.
Confirm the inbox URL and REST endpoints return 404 and existing agent connections still work. Keep the expanded
schema. Disabling the flag preserves stored requests and is separate from revoking a client. Typed answers and
chat updates ship independently.
