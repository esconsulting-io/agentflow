# Slack Agent Runbook

AgentFlow's standalone Slack Agent lets each tenant bring its own Slack app and install that app into its Slack workspace through OAuth. Tenant Slack app credentials and installed bot tokens are encrypted into that tenant database. Slack traffic enters through signed HTTP Events callbacks in production and runs through the same AgentFlow conversation runtime as HTTP chat, with `origin_type="slack_thread"`.

## Architecture

- Slack OAuth install and workspace settings are tenant-admin APIs under `/api/v1/admin/slack/*`.
- Slack app credentials are stored per tenant in `tenant_integrations` with integration id `slack_agent`.
- Slack installation tokens are stored per tenant in `slack_installations` and encrypted with `ENCRYPTION_KEY`.
- Production inbound delivery should use the tenant-specific callbacks mounted at `/api/v1/slack/tenants/{tenant_id}/events` and `/api/v1/slack/tenants/{tenant_id}/interactivity`.
- Shared callbacks at `/api/v1/slack/events` and `/api/v1/slack/interactivity` remain as a legacy fallback and require explicit tenant scanning.
- Socket Mode remains available for local/sandbox development, but should not be the production delivery path when a stable HTTPS API host is available.
- Supported inbound surfaces are DMs, app mentions, assistant thread lifecycle events, and Slack file events.
- Conversation origin IDs are deterministic: `slack:{team_id}:{channel_id}:{thread_ts}`.
- Slack assistant active context is stored separately from the assistant side-panel DM thread. AgentFlow only adds
  `assistant_thread.context.channel_id` as an `active_context` ref after the installed bot can read it with
  `conversations.info`; inaccessible or stale active context is cleared.
- Broad broadcast mentions (`<!here>`, `<!channel>`, `<!everyone>`) are blocked by default.

## Slack App Setup

Create a Slack app for each tenant environment. In the AgentFlow Slack settings panel, save the app's Client ID, Client Secret, Signing Secret, and optional Socket Mode App Token. The panel returns the exact Events API and Interactivity request URLs for that tenant.

Configure these app-level surfaces:

- Enable **Agents & AI Apps** so Slack exposes the assistant app capabilities and the `assistant:write` scope.
- Enable **Event Subscriptions** and set the Request URL to the tenant-specific Events Request URL from the AgentFlow panel.
- Enable **Interactivity & Shortcuts** and set the Request URL to the tenant-specific Interactivity Request URL from the AgentFlow panel.
- Add the SPA OAuth callback redirect URL shown by the host app, for example `https://app.example.com/settings/tools/slack/callback`.
- Keep Socket Mode disabled for production HTTP Events delivery.

Required bot scopes:

- `app_mentions:read`
- `assistant:write`
- `channels:read`
- `chat:write`
- `files:read`
- `groups:read`
- `im:history`
- `im:read`
- `im:write`
- `mpim:read`
- `usergroups:read`
- `users:read`
- `users:read.email`

Subscribe the app to these events:

- `app_mention`
- `assistant_thread_started`
- `assistant_thread_context_changed`
- `file_shared`
- `message.im`

The Events API request URL must answer Slack's URL verification challenge. The tenant-specific AgentFlow endpoint does this automatically once that tenant's Signing Secret is saved and the public API host is reachable by Slack.

## Environment

Set these on the web/API service. Do not put tenant Slack client secrets, signing secrets, or app tokens in deployment env vars.

```bash
SLACK_DEFAULT_AGENT_REF=SlackAgent
SLACK_BOT_SCOPES=app_mentions:read,assistant:write,channels:read,chat:write,files:read,groups:read,im:history,im:read,im:write,mpim:read,usergroups:read,users:read,users:read.email
SLACK_USER_SCOPES=
SLACK_EVENT_MAX_AGE_SECONDS=300
SLACK_FILE_MAX_BYTES=5242880
SLACK_BROAD_MENTION_POLICY=block
```

`SLACK_REDIRECT_URI` is optional. Prefer passing the redirect URI from the host UI when generating the OAuth install URL.

Only set these for legacy shared callback routes:

```bash
SLACK_SIGNING_SECRET=
SLACK_EVENT_TENANTS=tenant_a,tenant_b
```

`SLACK_EVENT_TENANTS` is the set of tenant database names this API process may scan when routing a signed callback through the shared legacy route. Tenant-specific callback routes do not scan.

Set these only for a local/sandbox Socket Mode worker:

```bash
SLACK_SOCKET_MODE_ENABLED=true
SLACK_TENANT_ID=tenant_a
SLACK_SOCKET_MODE_CONCURRENCY=8
```

The Socket Mode app token is read from that tenant's saved Slack app settings.

## OAuth Setup

1. Run tenant migrations through current head, including `0074_slack_agent_integrations.py` and `0100_tenant_integrations.py`.
2. In the SPA, open `/settings/tools?section=integrations` and use the Slack integration settings action.
3. Save the tenant Slack app Client ID, Client Secret, Signing Secret, and optional App Token.
4. Copy the tenant-specific Events and Interactivity URLs into the Slack app.
5. Generate an install URL with `GET /api/v1/admin/slack/oauth/install-url`.
6. Complete Slack OAuth and exchange the callback code with `POST /api/v1/admin/slack/oauth/exchange`.
7. Confirm `GET /api/v1/admin/slack/installations` shows an enabled installation with token fingerprints and no plaintext token values.
8. Confirm at least one Slack user is linked to an AgentFlow user.
9. Confirm `/api/v1/admin/slack/health` reports `status="ok"`.

Manual token save is available with `PUT /api/v1/admin/slack/installations/{slack_team_id}` for sandbox installs. Prefer OAuth for production.

## HTTP Events Deployment

The API service should:

- verify Slack signatures with the tenant's saved Signing Secret;
- acknowledge Events API and interactivity callbacks immediately;
- route tenant-specific callbacks without scanning other tenants;
- dedupe event IDs before invoking AgentFlow;
- route normalized turns to `SlackAgent`;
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

Socket Mode is an alternative local/sandbox delivery path when a stable public HTTP endpoint is not available.

Run exactly one Socket Mode worker process per Slack app token. The worker should:

- connect with the tenant's saved App Token;
- acknowledge Slack envelopes immediately;
- dedupe event IDs before invoking AgentFlow;
- route normalized turns to `SlackAgent`;
- stream visible response deltas with Slack streaming APIs and fall back to threaded `chat.postMessage`.

Do not scale Socket Mode horizontally with the same app token unless the process-level dedupe callback is wired to tenant persistence.

Reference command:

```bash
SLACK_TENANT_ID=tenant_a uv run python scripts/run_slack_socket_worker.py
```

## Local Sandbox Flow

1. Create a development Slack app. Use HTTP Events with a tunnel when possible; use Socket Mode only if exposing a tunnel is not convenient.
2. Install it into a test workspace.
3. Save the install using OAuth or the admin `PUT` endpoint.
4. Start the API with the tenant database selected.
5. For HTTP Events, set the Event Subscriptions and Interactivity request URLs to the tunnel's tenant-specific `/api/v1/slack/tenants/{tenant_id}/*` callbacks. For Socket Mode, save the app token in tenant settings and start one worker with `SLACK_TENANT_ID`.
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

1. Remove or disable the Slack app Event Subscriptions and Interactivity request URLs, or set the API callback route behind a maintenance block.
2. Disable affected workspaces with `PATCH /api/v1/admin/slack/installations/{slack_team_id}` and `{"is_enabled": false}`.
3. Revoke stored tokens with `DELETE /api/v1/admin/slack/installations/{slack_team_id}` if credentials are compromised.
4. If a database rollback is required, downgrade migration `0074_slack_agent_integrations`. Existing `slack_thread` conversations are converted to `embedded_chat` with their previous origin type copied into `origin_metadata.pre_downgrade_origin_type`.
