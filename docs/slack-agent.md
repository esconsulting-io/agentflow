# Slack bots

A Slack bot binding connects one tenant-owned Slack application to an existing AgentFlow agent. A tenant can run several bots in the same workspace. Each binding owns its encrypted app credentials, installations, commands, event receipts, and thread mappings. Slack user links are shared within the tenant and workspace.

Slack is a transport into the normal agent runtime. Tools, instructions, memory, knowledge bases, authorization, usage accounting, and budgets remain agent-owned. Customer agents and their branding belong in their extension repository.

## Execution and delivery

1. A tenant-specific HTTP callback verifies the selected bot's signing secret, workspace installation, and app identity. Socket Mode accepts the corresponding app's events and commands.
2. Before acknowledging, ingress saves a durable request. HTTP events/interactions use the existing outbox to hand off; slash commands queue directly. Both transports use the existing leased batch worker's `slack_turn` operation for agent execution.
3. The worker rechecks the Slack user link and installation, then invokes `AgentFlowSlackRuntimeService` and the standard chat execution path under the linked human identity. Receipt and job identities prevent duplicate callbacks from starting another turn.
4. New Slack threads use the bound agent. Existing threads retain their original conversation and agent after a binding is edited. Conversation origins and message IDs include the bot ID.
5. Replies stream into Slack threads. Slash-command replies are buffered and posted to the invoking channel. Commands require the bot to be in the channel; the private progress message verifies that before paid execution.
6. Server-managed files in presented artifacts are queued on the existing persistence outbox. The upload and share are separate durable steps. The share step retains Slack's file ID and checks existing shares after an uncertain response. Delivery retries reuse the saved attachment; they never invoke the agent or regenerate media.

A worker failure during a paid turn is not automatically redispatched. The normal batch lease/recovery machinery records the interrupted job. Thread participants can use the existing Regenerate action to explicitly request another turn. Delivery errors remain in the outbox with retry state; permanent identity/attachment violations are parked for operator review. If the database is unavailable when queueing files, the turn fails with a saved-output notice instead of a Regenerate action; retrieve the existing attachment from its conversation rather than running the agent again.

## Configure a bot

In the agent's **Slack** tab, a tenant admin creates a binding, chooses commands, saves that Slack app's credentials, and saves its workspace installation. Callback URLs are generated for the binding. This setup is separate from any host application's user-connected Slack account.

The same control plane is available under `/api/v1/admin/slack`:

- `GET /bots`, `POST /bots`, and `PUT /bots/{bot_id}` list/create/edit bindings. Agent IDs must identify an active agent in the tenant.
- `GET /settings?bot_id=...` returns credential presence and callback URLs; `PUT /settings?bot_id=...` saves encrypted credentials. Plaintext secrets are never returned.
- `GET /oauth/install-url?bot_id=...` starts OAuth; `POST /oauth/exchange?bot_id=...` exchanges its code and bot-scoped state. Pass the same bot ID throughout the flow.
- `PUT /installations/{team_id}?bot_id=...` supports an existing development app's bot token. OAuth is preferred for production installation.
- `POST /user-links` links a Slack member ID to the user's Auth0 subject, with optional email/display name. This is tenant-admin controlled; an arbitrary Slack ID cannot authenticate an AgentFlow user.
- `GET /health?bot_id=...` and `POST /installations/{team_id}/test?bot_id=...` inspect the selected binding and test its installation.

Existing callers that omit `bot_id` address the explicit default binding migrated from the original integration. They do not select the first configured bot.

Configure Slack with the URLs returned by the API:

```text
/api/v1/slack/tenants/{tenant}/commands?bot_id={bot_id}
/api/v1/slack/tenants/{tenant}/events?bot_id={bot_id}
/api/v1/slack/tenants/{tenant}/interactivity?bot_id={bot_id}
```

Command names must exactly match the binding. Slash commands require `commands` and `chat:write`. Generated file delivery additionally requires `files:read` and `files:write`. Mentions, DMs, assistant surfaces, and reading workspace context require their corresponding Slack scopes/events. Request only the capabilities the bot uses.

Invite the bot to the test channel and create the Slack user link before testing. The actor's AgentFlow permissions still govern execution.

## Image generation

`generate_image` is an ordinary assignable tool, usable by any agent through Slack or web chat. It creates a `generated_image` artifact with an `image_file_id` in the normal attachment store. Assign the artifact to agents that should advertise image output. The SPA displays the authenticated image and offers download.

The initial provider implementation supports one 1024×1024 medium PNG using OpenAI GPT Image 1.5. It resolves tenant OpenAI credentials and uses existing provider admission and durable usage settlement. Actual token usage determines the charge. A timeout is not automatically retried. The provider/model preset is owned by this shared capability, independently of the agent's chat model.

## Workers and configuration

Run the normal background worker for the batch and persistence outbox operations. No additional agent-specific worker or feature flag is required.

For Socket Mode, run `python scripts/run_slack_socket_worker.py` separately from web replicas. It discovers tenants using the normal tenant discovery rules and opens a connection per active bot with an app-level token. Profile/credential updates replace that bot's connection; disabling it stops the connection. The process accepts requests durably and does not initialize a second agent runtime.

Shared settings remain `SLACK_EVENT_MAX_AGE_SECONDS`, `SLACK_BROAD_MENTION_POLICY`, `SLACK_SOCKET_MODE_CONCURRENCY` (callback admission), `SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS`, and `SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS`. Store app secrets in the bot binding, rather than deployment environment variables. `SLACK_SIGNING_SECRET` and `SLACK_EVENT_TENANTS` remain specific to the original shared callback routes. Explicit tenant callback routes do not scan other tenants.

## Migration and release

Migration `0268_slack_bots` preserves the original app's encrypted credentials and installation identities in a default binding to its existing MainAgent. It scopes existing receipts, OAuth states, and threads to that binding, namespaces conversation origins without changing conversation IDs or owners, and upgrades pending outbox payloads.

Use a **strict maintenance** deployment: pause/drain old web, Socket Mode, and background workers before applying the migration, then start the matching new versions together. Old writers cannot insert into the new non-null bot ID columns. Drain or resolve interrupted paid provider attempts using the existing accounting runbook; do not automatically regenerate them.

A populated database cannot downgrade this migration by dropping bot data. Disable new bindings to stop use, preserve the database, and roll forward a correction. Test the upgrade against populated state before promotion.

Release verification covers separate text/image bots in the same workspace, duplicate commands, linked/unlinked users, disabled bots, existing-thread agent continuity, ordinary web-chat image generation, and upload retries that reuse stored media.
