# Slack Agent Runbook

AgentFlow's standalone Slack Agent lets each tenant bring its own Slack app and install that app into its Slack workspace through OAuth. Tenant Slack app credentials, Socket Mode app tokens, and installed bot tokens are encrypted into that tenant database. Slack traffic enters through either tenant-specific signed HTTP callbacks or tenant-scoped Socket Mode connections and runs through the same AgentFlow conversation runtime as HTTP chat, with `origin_type="slack_thread"`.

## Architecture

- Slack OAuth install and workspace settings are tenant-admin APIs under `/api/v1/admin/slack/*`.
- Slack app credentials are stored per tenant in `tenant_integrations` with integration id `slack_agent`.
- Slack installation tokens are stored per tenant in `slack_installations` and encrypted with `ENCRYPTION_KEY`.
- All Slack delivery is tenant-scoped. Every inbound HTTP callback route includes a tenant id, and every Socket Mode connection is opened from a tenant's saved app-level token.
- Production HTTP inbound delivery should use the tenant-specific callbacks mounted at `/api/v1/slack/tenants/{tenant_id}/events` and `/api/v1/slack/tenants/{tenant_id}/interactivity`.
- Production Socket Mode inbound delivery should run the dedicated worker with dynamic tenant discovery and one saved app token per Slack-enabled tenant.
- Shared callbacks at `/api/v1/slack/events` and `/api/v1/slack/interactivity` remain as a legacy fallback and require explicit tenant scanning.
- Human user linking is a separate Sign in with Slack/OpenID Connect flow under `/api/v1/slack/user-link/*`.
  It never adds `openid`, `profile`, or `email` to the admin bot-install OAuth request.
- Supported inbound surfaces are DMs, app mentions, assistant thread lifecycle events, and files attached to supported message events.
- Conversation origin IDs are deterministic: `slack:{team_id}:{channel_id}:{thread_ts}`.
- Slack assistant active context is stored separately from the assistant side-panel DM thread. AgentFlow only adds
  `assistant_thread.context.channel_id` as an `active_context` ref after the installed bot can read it with
  `conversations.info`; inaccessible or stale active context is cleared.
- Broad broadcast mentions (`<!here>`, `<!channel>`, `<!everyone>`) are blocked by default.

## Slack App Setup

Create a Slack app for each tenant environment. In the AgentFlow Slack settings panel, save the app's Client ID, Client Secret, Signing Secret, and optional Socket Mode App Token. The panel returns the exact HTTP Events API and Interactivity request URLs for that tenant.

## Human User Self-Linking

Configure every permitted application callback as an exact comma-separated value in
`SLACK_USER_LINK_REDIRECT_URIS`, and add the same URLs to the Slack app. The self-linking API is authenticated and
derives the target tenant and canonical human principal only from the verified request principal:

1. `GET /api/v1/slack/user-link` returns only the current principal's active workspace links.
2. `POST /api/v1/slack/user-link/oauth/start` accepts `slack_team_id` and `redirect_uri`. The workspace must be an
   enabled tenant installation and the callback must exactly match the deployment allowlist.
3. Redirect the browser to the returned `authorization_url`. This URL uses Slack's OpenID endpoint with the exact
   `openid profile email` scopes, `team`, nonce, state, and PKCE S256 challenge.
4. `POST /api/v1/slack/user-link/oauth/complete` accepts only the callback `code`, `state`, and the same
   `redirect_uri`. AgentFlow atomically consumes the hashed state, exchanges the code server-side, verifies Slack's
   signed ID token and nonce, confirms the same team/user through `openid.connect.userInfo`, and establishes the
   current principal's link.
5. `DELETE /api/v1/slack/user-link/{slack_team_id}` removes only the authenticated principal's link.

State expires after ten minutes and is single-use. It is bound to tenant, canonical principal, expected Slack
workspace, and exact redirect URI. The PKCE verifier is encrypted at rest. Slack OIDC access and ID tokens are used
only during completion and are never persisted, so unlink has no user credential to revoke. Link and unlink audit
records include only the link identifier and raw Slack team/user IDs; tokens, authorization codes, and profile fields
are excluded.

Conflicts return `409`: within one Slack workspace, one active Slack user maps to exactly one canonical AgentFlow
principal, and one canonical principal maps to exactly one active Slack user. Operators must resolve pre-existing
conflicts explicitly; migrations do not pick a winner or silently rewrite identity ownership.

Migration `0271_slack_user_self_linking` replaces the misleading `auth0_user_id` storage contract with
`principal_id`. Existing canonical human IDs migrate directly. Any legacy raw ID requires an exact
`AGENTFLOW_SLACK_USER_LINK_PRINCIPAL_MAP_JSON` entry whose value contains `provider`, `issuer`, `subject`, and
`kind="human"`; the migration fails closed if a row is unmapped or would violate active-link uniqueness. Downgrade
requires `AGENTFLOW_SLACK_USER_LINK_ROLLBACK_AUTH0_ISSUER` and succeeds only when every remaining link is a human
Auth0 principal from that exact issuer, because the previous runtime cannot represent other identity providers.

Configure these app-level surfaces:

- Enable **Agents & AI Apps** so Slack exposes the assistant app capabilities and the `assistant:write` scope.
- Enable **Event Subscriptions** and subscribe to the bot events listed below.
- For HTTP delivery, set the Event Subscriptions Request URL to the tenant-specific Events Request URL from the AgentFlow panel.
- For HTTP delivery, enable **Interactivity & Shortcuts** and set the Request URL to the tenant-specific Interactivity Request URL from the AgentFlow panel.
- For Socket Mode delivery, enable Socket Mode, generate an app-level token with `connections:write`, and save that `xapp-...` token in the tenant Slack settings. Socket Mode does not use public HTTP request URLs for Events or Interactivity.
- Add the SPA OAuth callback redirect URL shown by the host app, for example `https://app.example.com/settings/tools/slack/callback`.

Required bot scopes:

- `app_mentions:read`
- `assistant:write`
- `channels:history`
- `channels:read`
- `chat:write`
- `files:read`
- `groups:history`
- `groups:read`
- `im:history`
- `im:read`
- `im:write`
- `mpim:history`
- `mpim:read`
- `usergroups:read`
- `users:read`
- `users:read.email`

Subscribe the app to these events:

- `app_mention`
- `assistant_thread_started`
- `assistant_thread_context_changed`
- `message.im`

For HTTP delivery, the Events API request URL must answer Slack's URL verification challenge. The tenant-specific AgentFlow endpoint does this automatically once that tenant's Signing Secret is saved and the public API host is reachable by Slack.

## Environment

Set these on the web/API service. Do not put tenant Slack client secrets, signing secrets, or app tokens in deployment env vars.

```bash
SLACK_BOT_SCOPES=app_mentions:read,assistant:write,channels:history,channels:read,chat:write,files:read,groups:history,groups:read,im:history,im:read,im:write,mpim:history,mpim:read,usergroups:read,users:read,users:read.email
SLACK_USER_SCOPES=
SLACK_EVENT_MAX_AGE_SECONDS=300
SLACK_FILE_MAX_BYTES=5242880
SLACK_BROAD_MENTION_POLICY=block
```

`SLACK_USER_SCOPES` is reserved for non-OIDC user-token scopes on the admin install rail. AgentFlow rejects
`openid`, `profile`, and `email` there; those scopes belong only to the self-linking flow.

Slack runtime turns are owned by `MainAgent` so Slack-started threads appear and continue as normal AgentFlow conversations. Do not configure Slack to dispatch directly to a sub-agent; the root agent can route to Slack-specific specialists when needed.

`SLACK_REDIRECT_URI` is optional. Prefer passing the redirect URI from the host UI when generating the OAuth install URL.

Only set these for legacy shared callback routes:

```bash
SLACK_SIGNING_SECRET=
SLACK_EVENT_TENANTS=tenant_a,tenant_b
```

`SLACK_EVENT_TENANTS` is the set of tenant database names this API process may scan when routing a signed callback through the shared legacy route. Tenant-specific callback routes do not scan.

Set these on the dedicated Socket Mode worker:

```bash
SLACK_SOCKET_MODE_CONCURRENCY=8
SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS=30
SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS=60
```

The worker discovers tenant databases using the same precedence as migrations: `TENANT`, then `TENANT_NAMES` / `TENANT_DATABASES`, then PostgreSQL database discovery. It opens one Socket Mode connection for each discovered tenant that has a saved Slack app-level token. `SLACK_APP_TOKEN` is not a production fallback. Use `TENANT_DATABASES_EXCLUDE` for non-tenant databases that should be skipped during PostgreSQL discovery.

## OAuth Setup

1. Run tenant migrations through current head, including `0074_slack_agent_integrations.py` and `0100_tenant_integrations.py`.
2. In the SPA, open `/settings/tools?section=integrations` and use the Slack integration settings action.
3. Save the tenant Slack app Client ID, Client Secret, Signing Secret, and optional App Token.
4. For HTTP delivery, copy the tenant-specific Events and Interactivity URLs into the Slack app. For Socket Mode, save the app-level token instead.
5. Generate an install URL with `GET /api/v1/admin/slack/oauth/install-url`.
6. Complete Slack OAuth and exchange the callback code with `POST /api/v1/admin/slack/oauth/exchange`.
7. Confirm `GET /api/v1/admin/slack/installations` shows an enabled installation with token fingerprints and no plaintext token values.
8. Have each human complete the separate self-linking flow and confirm `GET /api/v1/slack/user-link` returns their
   expected workspace identity.
9. Confirm `/api/v1/admin/slack/health` reports `status="ok"`.

Manual token save is available with `PUT /api/v1/admin/slack/installations/{slack_team_id}` for sandbox installs. Prefer OAuth for production.

## HTTP Events Deployment

The API service should:

- verify Slack signatures with the tenant's saved Signing Secret;
- acknowledge Events API and interactivity callbacks immediately;
- route tenant-specific callbacks without scanning other tenants;
- dedupe event IDs before invoking AgentFlow;
- route normalized turns to `MainAgent`;
- stream visible response deltas with Slack streaming APIs and fall back to threaded `chat.postMessage`.

Production smoke test:

1. Confirm `GET /api/v1/admin/slack/health` shows client ID, client secret, signing secret, and at least one enabled installation after OAuth.
2. In Slack, DM the app and confirm the response appears in the same thread.
3. Mention the app in a channel where it is present and confirm it replies in thread.
4. Open the Slack assistant surface and confirm suggested prompts/status/title behavior.
5. While the assistant surface is open, switch the active Slack channel and confirm the next AgentFlow turn includes an
   `active_context` Slack channel ref only when the app has channel access.
6. Click a regenerate button on an AgentFlow Slack response and confirm the interactivity callback re-runs the turn.
7. Attach a small file and confirm the file is ingested or gracefully rejected by size/policy.
8. Restart the API while Slack retries an event and confirm duplicate replies are not created.

## Socket Mode Deployment

Run the dedicated worker as one service replica. The worker supervises one tenant-scoped Socket Mode connection per discovered Slack-enabled tenant. Each connection should:

- connect with the tenant's saved App Token;
- acknowledge Slack envelopes immediately;
- dedupe event IDs before invoking AgentFlow;
- route normalized turns to `MainAgent`;
- stream visible response deltas with Slack streaming APIs and fall back to threaded `chat.postMessage`.

Do not scale Socket Mode horizontally with the same tenant app token unless a distributed connection lease is added. Event receipts are tenant-persistent and protect AgentFlow from duplicate turns, but a single live socket per tenant/app token keeps delivery behavior predictable.

The worker does not crash-loop when a tenant is missing Slack app settings or its app token. It logs the tenant configuration gap and retries so operators can save the token without redeploying.

Tenant discovery retries twice at `SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS` intervals, then exits with a nonzero status on the third consecutive failure. A successful discovery, including an empty tenant list, resets this failure count. Run the worker under a service supervisor that replaces failed tasks. ECS injects secret values when a task starts, so replacing the task reloads rotated database credentials; retrying inside the same process cannot refresh them. Task replacement does not repair an incorrect secret or database permission. Check credential references and rotation delivery before requesting another rotation.

Reference command:

```bash
uv run python scripts/run_slack_socket_worker.py
```

## Local Sandbox Flow

1. Create a development Slack app.
2. Install it into a test workspace.
3. Save the install using OAuth or the admin `PUT` endpoint.
4. Start the API with the tenant database selected.
5. For HTTP Events, set the Event Subscriptions and Interactivity request URLs to the tunnel's tenant-specific `/api/v1/slack/tenants/{tenant_id}/*` callbacks. For Socket Mode, save the app token in tenant settings and start the worker. Use `TENANT=tenant_a` only when you want a local worker to pin discovery to one tenant.
6. Verify:
   - DM reply;
   - app mention reply in thread;
   - assistant thread event handling;
   - active assistant context capture and stale context clearing;
   - Slack file attachment ingestion;
   - user, channel, usergroup, and file context refs;
   - unmapped user setup response;
   - restart while Slack retries an event without duplicate replies;
   - streaming fallback when Slack returns an unsupported streaming method error.

## Rollback

1. Remove or disable the Slack app Event Subscriptions and Interactivity request URLs, disable Socket Mode on the Slack app, or set the API callback route behind a maintenance block.
2. Disable affected workspaces with `PATCH /api/v1/admin/slack/installations/{slack_team_id}` and `{"is_enabled": false}`.
3. Revoke stored tokens with `DELETE /api/v1/admin/slack/installations/{slack_team_id}` if credentials are compromised.
4. If a database rollback is required, downgrade migration `0074_slack_agent_integrations`. Existing `slack_thread` conversations are converted to `embedded_chat` with their previous origin type copied into `origin_metadata.pre_downgrade_origin_type`.
