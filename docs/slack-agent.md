# Slack bots

A Slack bot binding connects one tenant-owned Slack application to an existing AgentFlow agent. A tenant can run several bots in the same workspace. Each binding owns its encrypted app credentials, installations, commands, event receipts, and thread mappings. Slack user links are shared within the tenant and workspace.

Slack is a transport into the normal agent runtime. Tools, instructions, memory, knowledge bases, authorization, usage accounting, and budgets remain agent-owned. Customer agents and their branding belong in their extension repository.

- Slack OAuth install and workspace settings are tenant-admin APIs under `/api/v1/admin/slack/*`.
- Each tenant-owned Slack bot (`slack_bots`) binds one Slack app to one existing agent and stores that app's encrypted credentials; installations, OAuth states, event receipts and thread bindings carry `bot_id`. Migration `0313_slack_bots` moves a tenant's pre-existing `slack_agent` app into a default bot bound to `MainAgent`.
- Slack installation tokens are stored per tenant in `slack_installations` and encrypted with `ENCRYPTION_KEY`.
- All Slack delivery is tenant-scoped. Every inbound HTTP callback route includes a tenant id, and every Socket Mode connection is opened from a tenant's saved app-level token.
- Production HTTP inbound delivery should use the tenant-specific callbacks mounted at `/api/v1/slack/tenants/{tenant_id}/events` and `/api/v1/slack/tenants/{tenant_id}/interactivity`.
- Production Socket Mode inbound delivery should run the dedicated worker with dynamic tenant discovery and one saved app token per Slack-enabled tenant.
- Shared callbacks at `/api/v1/slack/events` and `/api/v1/slack/interactivity` remain as a legacy fallback and require explicit tenant scanning.
- Human user linking is a separate Sign in with Slack/OpenID Connect flow under `/api/v1/slack/user-link/*`.
  It never adds `openid`, `profile`, or `email` to the admin bot-install OAuth request.
- Supported inbound surfaces are DMs, app mentions, replies in bot-owned channel threads, assistant thread lifecycle events, and files attached to supported message events.
- For a mention, DM reply or follow-up in an already bound thread, the bot also checks the exact parent message for files using its own history scope. Files on the reply come first. The combined set uses the ordinary attachment limits. Unbound channel replies without a mention are ignored.
- In Slack app settings, enable **Event Subscriptions → Delayed Events** and verify the callback URL. This extends Slack's best-effort retries for missed HTTP events during maintenance. It does not cover slash commands or interactions. Keep the existing durable enqueue before acknowledgment and event ID deduplication on retries.
- Conversation origin IDs are deterministic: `slack:{team_id}:{channel_id}:{thread_ts}`.
- Slack assistant active context is stored separately from the assistant side-panel DM thread. AgentFlow only adds
  `assistant_thread.context.channel_id` as an `active_context` ref after the installed bot can read it with
  `conversations.info`; inaccessible or stale active context is cleared.
- Broad broadcast mentions (`<!here>`, `<!channel>`, `<!everyone>`) are blocked by default.
## Execution and delivery

1. A tenant-specific HTTP callback verifies the selected bot's signing secret, workspace installation, and app identity. Socket Mode accepts the corresponding app's events and commands.
2. Before acknowledging, ingress saves a durable request. HTTP events/interactions use the existing outbox to hand off; slash commands queue directly. Both transports use the existing leased batch worker's `slack_turn` operation for agent execution.
3. The worker rechecks the installation and the linked or verified workspace-member identity, then invokes the shared `AgentFlowChannelRuntimeService` and the standard chat execution path. Bot charging and tenant limits remain enforced; see [workspace access](slack-workspace-access.md). Receipt and job identities prevent duplicate callbacks from starting another turn.

Slack and Teams use `agentflow_core.channels.ChannelRuntimeRequest` and the app-owned
`AgentFlowChannelRuntimeService` for canonical human actor, tenant funding, bot charging and native turn admission.
The channel integration still owns signature verification, installation/user linking and output delivery: Slack
renders rich public events and files; Teams sends completed visible text. Neither the runtime contract nor reporting
source composition grants a new provider spending authority. Usage reporting receives the supported Slack/Teams
sources explicitly at app composition and resolves them in one bounded read.

4. New Slack threads use the bound agent. Existing threads retain their original conversation and agent after a binding is edited. Conversation origins and message IDs include the bot ID.
5. Replies stream into Slack threads. Slash commands post a persistent root anchor in the invoking channel and reply inside that thread. The root identifies the requester and command without republishing private command arguments. Posting the root verifies channel participation before paid execution.
6. Server-managed files and surrounding text are queued as an ordered response on the existing persistence outbox. Each upload checkpoints its reserved Slack file ID before proceeding to the next file. Files are finalized privately, then posted together with native Markdown and inline image blocks in the agent's presentation order. Other file formats use Slack file permalinks. The share step checks existing file shares after an uncertain post response. Delivery retries reuse the saved attachment and reserved uploads; they never invoke the agent or regenerate media.

Image generation uses a Slack loading card for any agent calling `generate_image`. Slack requests include existing tool lifecycle events; nested tool/sub-agent text is excluded from the reply. The card shows **Generating image…**, then **Uploading image…**, and the existing outbox replaces that same message with the ordered image/text response. Slash commands retain their root anchor; image progress and final delivery happen inside its thread. Failed execution or queueing removes the card; a lost final-update acknowledgement retries the same message without reposting or regenerating the image. This is a Slack-native card, not a progressive image preview.

## Human User Self-Linking

Configure every permitted application callback as an exact comma-separated value in
`SLACK_USER_LINK_REDIRECT_URIS`, and add the same URLs to every Slack bot's app (automatic provisioning adds them to
the manifest's redirect URLs). The self-linking API is authenticated and
derives the target tenant and canonical human principal only from the verified request principal:

1. `GET /api/v1/slack/user-link` returns only the current principal's active workspace links.
2. `POST /api/v1/slack/user-link/oauth/start` accepts `slack_team_id` and `redirect_uri`. The workspace must have an
   enabled installation of an active bot, and the callback must exactly match the deployment allowlist. The flow uses
   that bot's Slack app (the earliest such installation when several bots serve the workspace) and binds the state to
   it (migration `0315_slack_user_link_state_bot`); there is no default-bot fallback.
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
Slash-command progress uses a temporary bot message in the channel. Its timestamp follows file responses through the outbox, which removes progress only after the final response is shared. Cleanup retries reconcile the existing file share and never repost the answer. Text responses and synchronous failures clear progress when execution returns. Slack's `chat.postEphemeral` messages cannot be deleted through the Web API, so older private progress notices disappear when the client reloads.

A worker failure during a paid turn is not automatically redispatched. The normal batch lease/recovery machinery records the interrupted job. Thread participants can use the existing Regenerate action to explicitly request another turn. Delivery errors remain in the outbox with retry state; permanent identity/attachment violations are parked for operator review. If the database is unavailable when queueing files, the turn fails with a saved-output notice instead of a Regenerate action; retrieve the existing attachment from its conversation rather than running the agent again.

## Configure a bot

In an existing agent’s **Integrations** tab, beside **Guardrails**, a tenant admin chooses **Slash commands**, **@mentions**, or both, enters the app name, then selects **Create and connect bot**. Each binding creates a separate Slack app and bot identity. The app name is limited to 35 characters. **Display name** defaults to the agent's public name and can be overridden independently, up to 80 characters. Slack derives the public handle; the old creation key is retained only for safe setup resumption. Admins can choose or upload a bot icon. Mention-only bots need no slash command.

Assign **Read Slack Channel** to let an agent look up earlier messages with the bound workspace bot. Grant history scopes and `channels:read` and `groups:read` for cross-channel membership checks. Other channels require bot and requester membership. External shared channels and incomplete membership lists are excluded from cross-channel reads. Private history requires a private destination whose members all belong to the source. No personal Slack connection is used.

Enable **Thread replies** to continue an already-bound channel conversation without mentioning the bot again. Managed provisioning subscribes to the message events corresponding to the selected history scopes; apply the changes and reconnect to grant them. The agent’s **Reply behavior** setting controls whether it replies to follow-ups. The same policy applies to direct mentions. Unrelated channel messages and unbound threads are ignored before execution. Replies use the same persisted conversation, history and participant grants as the app. Slack chats appear under **Your Chats**; new threads include an authenticated **Open conversation in the app** link when the deployment web origin is configured. Existing slash-command responses without a durable thread binding are not guessed or reassigned: start a new command/thread to use continuation.

First enable bot creation once for the tenant: generate a Slack app configuration token in Slack's app dashboard and enter its **refresh token** under **Enable Slack bot creation**. This authority is scoped to the Slack user and workspace that issued it and is shared across the tenant's agents. The server verifies and encrypts the replacement access/refresh pair; secrets are write-only. Access tokens refresh on use, without another worker. Slack's final installation consent screen remains required for each bot.

Automatic creation uses the deployment’s public HTTPS callbacks, validates the manifest, creates the Slack app, saves its credentials, and configures the selected entry points before starting the existing state-bound OAuth flow. Slash commands are registered only when selected. Mentions use `app_mentions:read` and the `app_mention` Events API subscription. Thread replies use `channels:history`, `groups:history` and `mpim:history`; DM delivery subscribes to `message.im` only when `im:history` is requested. Slack requires its Events request URL to be verified in the app settings for HTTP mention delivery. The bot must be a member of the channel where it is mentioned. Local Socket Mode remains advanced setup. A new Socket Mode app still needs a per-app connection token from Slack's console. Localhost callbacks cannot be provisioned as public HTTP endpoints.

For managed apps, **Apply changes and reconnect** updates that same Slack app and requests consent for changed scopes. Its creation username is retained. Existing manually configured apps require matching permissions and Events subscriptions in Slack; merely clearing the commands field does not enable mentions. Disabling mentions also blocks ingress and rechecks queued events before agent execution.

The saved app ID is reused after configuration failure. Concurrent creation and uncertain creation outcomes never automatically create another app. If Slack's create response is lost or reports a possible partial success, inspect the Slack app dashboard and recover using advanced manual credentials. Explicitly saving manual credentials transfers this binding out of automated app management; older provisioning requests cannot overwrite that choice.

To attach an existing app, save its credentials under advanced settings, copy the displayed OAuth callback URL into Slack's redirect allowlist, configure its commands/callbacks, and choose **Connect to Slack**. OAuth returns to the selected agent, bot, and workspace. This setup is separate from any host application's user-connected Slack account.

OAuth automatically links the human installer using the verified login subject. Under linked accounts, choose **My account** or select another person from the host application's tenant user directory, then enter their Slack member ID. The UI does not infer identity from an email address. Unlinking disables the workspace mapping for every bot in that workspace; links are shared by workspace, not duplicated per bot. App credentials and manual token installation remain advanced setup options.

The same control plane is available under `/api/v1/admin/slack`:

- `GET /bots`, `POST /bots`, and `PUT /bots/{bot_id}` list/create/edit bindings. Agent IDs must identify an active agent in the tenant.
- `GET /settings?bot_id=...` returns credential presence and callback URLs; `PUT /settings?bot_id=...` saves encrypted credentials. Plaintext secrets are never returned.
- `GET /provisioning` reads safe tenant creation-authority status. `PUT /provisioning` verifies and encrypts an administrator-supplied configuration refresh token. `POST /bots/{bot_id}/provision` creates/configures the saved binding with server-generated callbacks, an explicit Slack `bot_username`, and an OAuth `redirect_uri`.
- `GET /oauth/install-url?bot_id=...` starts OAuth; `POST /oauth/exchange?bot_id=...` exchanges its code and bot-scoped state. Pass the same bot ID throughout the flow.
- `PUT /installations/{team_id}?bot_id=...` supports an existing development app's bot token. OAuth is preferred for production installation.
- `GET /user-links?slack_team_id=...&bot_id=...` lists workspace mappings. `POST /user-links?bot_id=...` links a Slack member ID to a selected user's Auth0 subject, with optional email/display name. `POST /user-links/me` derives the current human's subject from their verified identity and requires an enabled installation of an active bot in that workspace (it takes no `bot_id`). `POST /user-links` requires an enabled installation for the selected bot.
- `DELETE /user-links/{link_id}?bot_id=...` deactivates a mapping only within a workspace installed for that bot, including disabled installations for cleanup. All linking operations require tenant-admin permission; arbitrary Slack IDs cannot authenticate AgentFlow users.
- `GET /health?bot_id=...` and `POST /installations/{team_id}/test?bot_id=...` inspect the selected binding and test its installation.

Existing callers that omit `bot_id` address the explicit default binding migrated from the original integration. They do not select the first configured bot.

Configure Slack with the URLs returned by the API:

```text
/api/v1/slack/tenants/{tenant}/commands?bot_id={bot_id}
/api/v1/slack/tenants/{tenant}/events?bot_id={bot_id}
/api/v1/slack/tenants/{tenant}/interactivity?bot_id={bot_id}
```

`SLACK_USER_SCOPES` is reserved for non-OIDC user-token scopes on the admin install rail. AgentFlow rejects
`openid`, `profile`, and `email` there; those scopes belong only to the self-linking flow.

Slack runtime turns run as the bot's bound agent, so Slack-started threads appear and continue as normal AgentFlow conversations of that agent. Human Slack users are linked by canonical `principal_id` per workspace; links are shared by every bot installed in that workspace. Self-linking uses the app of a bot installed in the user's workspace.
Command names must exactly match the binding. Slash commands require `commands` and `chat:write`. Generated file delivery additionally requires `files:read` and `files:write`. Mentions, DMs, assistant surfaces, and reading workspace context require their corresponding Slack scopes/events. Request only the capabilities the bot uses.

Invite the bot to the test channel and create the Slack user link before testing. The actor's AgentFlow permissions still govern execution.

## Image generation

`generate_image` is an ordinary assignable tool, usable by any agent through Slack or web chat. It creates a `generated_image` artifact with an `image_file_id` in the normal attachment store. Assign the artifact to agents that should advertise image output. The SPA displays the authenticated image and offers download.

Image models use the existing model catalog, tenant provider integrations, allowlists, and credential policy. Supported catalog entries are OpenAI GPT Image 2.6 Flare, OpenAI GPT Image 2.6 Sunburst, and Google Gemini 3.1 Flash Image. Vision input support alone does not make a model capable of generating images.

Choose a tenant default in Model Access. Calls that omit `model` require that default; leaving it unset does not select another model automatically. The shared `generate_image` tool accepts only an enabled image model with available credentials under the tenant's key-source policy; OpenAI is not required. Agents have no image-model setting. An explicitly selected model with unavailable credentials or a disabled provider fails clearly; it does not silently switch providers. The agent's conversational model is independent of its image model.

GPT Image 1.5 was shut down by OpenAI on December 1, 2026 and is no longer selectable. The retirement migration moves saved defaults, enabled/disabled selections, BYO allowlists, and `generate_image` model locks to GPT Image 2.6 Flare. Historical image artifacts and usage retain their original model identity.

The tool accepts `size`, `quality`, `aspect_ratio`, `background`, and `output_format`. Supported values and defaults come from the selected model's catalog capabilities; incompatible options fail before provider dispatch. Each call generates one image. Existing provider admission and durable usage settlement capture actual input, text/thinking output, and image-output token charges. Timeouts are not automatically retried.

The result includes `artifact_ids`, `image_file_id`, actual dimensions, model, and a ready-to-use `<artifact ref="art_ID" />` display reference. Agents can present the saved artifact again without generating another image, or compose references inside the existing `<gallery>` layout. File IDs can be reused by artifacts that accept normal attachment references. The SPA renders the stored image with its actual aspect ratio and authenticated download. The tool result gives the calling model structured references; it does not attach image pixels to the model's context.

`generate_image` is not automatically attached to every new agent. Assign it and the `generated_image` artifact through the existing agent catalog, or declare initial assignments in an extension manifest. An installation's own image agent keeps its assignments and prompt in its extension.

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
Slack's native Markdown rendering handles bold, lists, links, and code in buffered replies as well as streamed replies. Native Markdown payloads follow Slack's documented 12,000-character limit; the complete answer remains in AgentFlow. Text replies stream normally. Once image generation starts, following response text stays buffered with the image so an introduction is not shown while its image is still uploading.

## Workers and configuration

Run the normal background worker for the batch and persistence outbox operations. No additional agent-specific worker or feature flag is required.

For Socket Mode, run `python agentflow_core/scripts/run_slack_socket_worker.py` separately from web replicas. It discovers tenants using the normal tenant discovery rules and opens a connection per active bot with an app-level token. Profile/credential updates replace that bot's connection; disabling it stops the connection. The process accepts requests durably and does not initialize a second agent runtime.

Shared settings remain `SLACK_EVENT_MAX_AGE_SECONDS`, `SLACK_BROAD_MENTION_POLICY`, `SLACK_SOCKET_MODE_CONCURRENCY` (callback admission), `SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS`, and `SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS`. Store app secrets in the bot binding, rather than deployment environment variables. `SLACK_SIGNING_SECRET` and `SLACK_EVENT_TENANTS` remain specific to the original shared callback routes. Explicit tenant callback routes do not scan other tenants.

## Migration and release

Migration `0313_slack_bots` preserves the original app's encrypted credentials and installation identities in a default binding to its existing MainAgent. It scopes existing receipts, OAuth states, and threads to that binding, namespaces conversation origins without changing conversation IDs or owners, and upgrades pending outbox payloads.

Migration `0325_tool_owned_image_model` moves an unambiguous existing agent choice to the tenant default and removes agent overrides. Conflicting saved choices stop migration for an explicit administrator decision. Unset defaults retain automatic provider-aware selection.

Use a **strict maintenance** deployment: pause/drain old web, Socket Mode, and background workers before applying the migration, then start the matching new versions together. Old writers cannot insert into the new non-null bot ID columns. Drain or resolve interrupted paid provider attempts using the existing accounting runbook; do not automatically regenerate them.

A populated database cannot downgrade this migration by dropping bot data. Disable new bindings to stop use, preserve the database, and roll forward a correction. Test the upgrade against populated state before promotion.

Release verification covers separate text/image bots in the same workspace, duplicate commands, linked/unlinked users, disabled bots, existing-thread agent continuity, ordinary web-chat image generation, and upload retries that reuse stored media.

The worker does not crash-loop when a tenant is missing Slack app settings or its app token. It logs the tenant configuration gap and retries so operators can save the token without redeploying.

Tenant and bot discovery retries twice at `SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS` intervals, then exits with a nonzero status on the third consecutive failure. A successful discovery, including an empty tenant list, resets this failure count. Run the worker under a service supervisor that replaces failed tasks. ECS injects secret values when a task starts, so replacing the task reloads rotated database credentials; retrying inside the same process cannot refresh them. Task replacement does not repair an incorrect secret or database permission. Check credential references and rotation delivery before requesting another rotation.

Reference command:

```bash
uv run python agentflow_core/scripts/run_slack_socket_worker.py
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
   - the agent sees the thread it replies in (the `slack_thread` context ref, read with the bot token for the thread's conversation owner and Slack participants only) and file context refs;
   - unmapped user setup response;
   - restart while Slack retries an event without duplicate replies;
   - streaming fallback when Slack returns an unsupported streaming method error.

## Rollback

1. Remove or disable the Slack app Event Subscriptions and Interactivity request URLs, disable Socket Mode on the Slack app, or set the API callback route behind a maintenance block.
2. Disable affected workspaces with `PATCH /api/v1/admin/slack/installations/{slack_team_id}` and `{"is_enabled": false}`.
3. Revoke stored tokens with `DELETE /api/v1/admin/slack/installations/{slack_team_id}` if credentials are compromised.
4. If a database rollback is required, downgrade migration `0074_slack_agent_integrations`. Existing `slack_thread` conversations are converted to `embedded_chat` with their previous origin type copied into `origin_metadata.pre_downgrade_origin_type`.
Image-loading regressions cover visibility before the provider wait, buffering of introductory prose, suppression of nested tool text, cleanup on failed or text-only execution, command-message reuse, and idempotent replacement after a lost Slack update acknowledgement.

### Agent replies in channel threads

After a human brings agents into the same channel thread, their replies use the receiving agent’s reply mode.
Only active bots installed in the same tenant and workspace with a binding to that thread can take part.
The sending bot acts as itself. The receiving bot funds the turn. Conversation links and image progress notices
do not start turns. Each sender can wake each recipient once until a newer human message arrives, even when
the agent chooses silence. This bounds exchanges even if every agent always replies.

For regression QA, mention three agents together, ask one to address another, then check that unrelated
agents stay quiet and the thread settles. A new human request should allow another handoff.

A streamed answer may have no usable message callback. After Slack acknowledges a reply, the worker queues
its channel, thread and message timestamps for the other bound agents in one batch. Each recipient reads
that exact message with its own installation before ordinary thread admission. The same per-sender claim
covers both delivery paths. A peer gets chat permission only in the verified receiving conversation.
