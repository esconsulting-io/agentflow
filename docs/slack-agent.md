# Slack Agent Operator Runbook

AgentFlow's standalone Slack Agent uses an AgentFlow-owned Slack app per environment. Slack traffic enters through a dedicated Socket Mode worker and runs through the same AgentFlow conversation runtime as HTTP chat, with `origin_type="slack_thread"`.

## Architecture

- Slack OAuth install and workspace settings are tenant-admin APIs under `/api/v1/admin/slack/*`.
- Slack installation tokens are stored per tenant in `slack_installations` and encrypted with `ENCRYPTION_KEY`.
- Socket Mode must run in a dedicated worker process. Do not run it in every web replica.
- Supported inbound surfaces are DMs, app mentions, assistant thread lifecycle events, and Slack file events.
- Conversation origin IDs are deterministic: `slack:{team_id}:{channel_id}:{thread_ts}`.
- Broad broadcast mentions (`<!here>`, `<!channel>`, `<!everyone>`) are blocked by default.

## Slack App Manifest

Create a Slack app for each environment and enable Socket Mode.

Required app-level token:

- `connections:write`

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

## Environment

Set these on the web/API service:

```bash
SLACK_CLIENT_ID=
SLACK_CLIENT_SECRET=
SLACK_SIGNING_SECRET=
SLACK_REDIRECT_URI=https://app.example.com/settings/integrations/slack/callback
SLACK_DEFAULT_AGENT_REF=SlackAgent
SLACK_BOT_SCOPES=app_mentions:read,assistant:write,channels:read,chat:write,files:read,groups:read,im:history,im:read,im:write,mpim:read,usergroups:read,users:read,users:read.email
SLACK_USER_SCOPES=
SLACK_FILE_MAX_BYTES=5242880
SLACK_BROAD_MENTION_POLICY=block
```

Set these only on the Socket Mode worker:

```bash
SLACK_SOCKET_MODE_ENABLED=true
SLACK_APP_TOKEN=xapp-...
SLACK_SOCKET_MODE_CONCURRENCY=8
SLACK_EVENT_MAX_AGE_SECONDS=300
```

## OAuth Setup

1. Run migration `0074_slack_agent_integrations.py`.
2. Confirm `/api/v1/admin/slack/health` reports `status="ok"`.
3. Generate an install URL with `GET /api/v1/admin/slack/oauth/install-url`.
4. Complete Slack OAuth and exchange the callback code with `POST /api/v1/admin/slack/oauth/exchange`.
5. Confirm `GET /api/v1/admin/slack/installations` shows an enabled installation with token fingerprints and no plaintext token values.

Manual token save is available with `PUT /api/v1/admin/slack/installations/{slack_team_id}` for sandbox installs. Prefer OAuth for production.

## Socket Mode Deployment

Run exactly one Socket Mode worker process per Slack app token. The worker should:

- connect with `SLACK_APP_TOKEN`;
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

1. Create a development Slack app with Socket Mode enabled.
2. Install it into a test workspace.
3. Save the install using OAuth or the admin `PUT` endpoint.
4. Start the API with the tenant database selected.
5. Start one Socket Mode worker with the app token.
6. Verify:
   - DM reply;
   - app mention reply in thread;
   - assistant thread event handling;
   - Slack file attachment ingestion;
   - user, channel, usergroup, and file context refs;
   - unmapped user setup response;
   - restart while Slack retries an event without duplicate replies;
   - streaming fallback when Slack returns an unsupported streaming method error.

## Rollback

1. Disable the worker by setting `SLACK_SOCKET_MODE_ENABLED=false` and stopping the worker process.
2. Disable affected workspaces with `PATCH /api/v1/admin/slack/installations/{slack_team_id}` and `{"is_enabled": false}`.
3. Revoke stored tokens with `DELETE /api/v1/admin/slack/installations/{slack_team_id}` if credentials are compromised.
4. If a database rollback is required, downgrade migration `0073`. Existing `slack_thread` conversations are converted to `embedded_chat` with their previous origin type copied into `origin_metadata.pre_downgrade_origin_type`.
