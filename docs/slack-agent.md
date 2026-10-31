# Slack bots

A Slack bot binding connects one tenant-owned Slack application to an existing AgentFlow agent. A tenant can run several bots in the same workspace. Each binding owns its encrypted app credentials, installations, commands, event receipts, and thread mappings. Slack user links are shared within the tenant and workspace.

Slack is a transport into the normal agent runtime. Tools, instructions, memory, knowledge bases, authorization, usage accounting, and budgets remain agent-owned. Customer agents and their branding belong in their extension repository.

## Execution and delivery

1. A tenant-specific HTTP callback verifies the selected bot's signing secret, workspace installation, and app identity. Socket Mode accepts the corresponding app's events and commands.
2. Before acknowledging, ingress saves a durable request. HTTP events/interactions use the existing outbox to hand off; slash commands queue directly. Both transports use the existing leased batch worker's `slack_turn` operation for agent execution.
3. The worker rechecks the Slack user link and installation, then invokes `AgentFlowSlackRuntimeService` and the standard chat execution path under the linked human identity. Receipt and job identities prevent duplicate callbacks from starting another turn.
4. New Slack threads use the bound agent. Existing threads retain their original conversation and agent after a binding is edited. Conversation origins and message IDs include the bot ID.
5. Replies stream into Slack threads. Slash-command replies are buffered and posted to the invoking channel. Commands require the bot to be in the channel; the temporary progress message verifies that before paid execution.
6. Server-managed files and surrounding text are queued as an ordered response on the existing persistence outbox. Each upload checkpoints its reserved Slack file ID before proceeding to the next file. Files are finalized privately, then posted together with native Markdown and inline image blocks in the agent's presentation order. Other file formats use Slack file permalinks. The share step checks existing file shares after an uncertain post response. Delivery retries reuse the saved attachment and reserved uploads; they never invoke the agent or regenerate media.

Image generation uses a Slack loading card for any agent calling `generate_image`. Slack requests include existing tool lifecycle events; nested tool/sub-agent text is excluded from the reply. The card shows **Generating image…**, then **Uploading image…**, and the existing outbox replaces that same message with the ordered image/text response. Slash commands reuse their initial progress message. Failed execution or queueing removes the card; a lost final-update acknowledgement retries the same message without reposting or regenerating the image. This is a Slack-native card, not a progressive image preview.

Slash-command progress uses a temporary bot message in the channel. Its timestamp follows file responses through the outbox, which removes progress only after the final response is shared. Cleanup retries reconcile the existing file share and never repost the answer. Text responses and synchronous failures clear progress when execution returns. Slack's `chat.postEphemeral` messages cannot be deleted through the Web API, so older private progress notices disappear when the client reloads.

A worker failure during a paid turn is not automatically redispatched. The normal batch lease/recovery machinery records the interrupted job. Thread participants can use the existing Regenerate action to explicitly request another turn. Delivery errors remain in the outbox with retry state; permanent identity/attachment violations are parked for operator review. If the database is unavailable when queueing files, the turn fails with a saved-output notice instead of a Regenerate action; retrieve the existing attachment from its conversation rather than running the agent again.

## Configure a bot

In an existing agent’s **Integrations** tab, beside **Guardrails**, a tenant admin chooses **Slash commands**, **@ mentions**, or both, enters the app name and explicit Slack username, then selects **Create and connect bot**. Each binding creates a separate Slack app and bot identity. The username accepts lowercase letters, numbers, dots, underscores, and hyphens, up to 80 characters; the app display name is limited to 35 characters. Mention-only bots need no slash command.

First enable bot creation once for the tenant: generate a Slack app configuration token in Slack's app dashboard and enter its **refresh token** under **Enable Slack bot creation**. This authority is scoped to the Slack user and workspace that issued it and is shared across the tenant's agents. The server verifies and encrypts the replacement access/refresh pair; secrets are write-only. Access tokens refresh on use, without another worker. Slack's final installation consent screen remains required for each bot.

Automatic creation uses the deployment’s public HTTPS callbacks, validates the manifest, creates the Slack app, saves its credentials, and configures the selected entry points before starting the existing state-bound OAuth flow. Slash commands are registered only when selected. Mentions add only `app_mentions:read` and the `app_mention` Events API subscription; neither DMs nor channel-history access are added. Slack requires its Events request URL to be verified in the app settings for HTTP mention delivery. The bot must be a member of the channel where it is mentioned. Local Socket Mode remains advanced setup. A new Socket Mode app still needs a per-app connection token from Slack's console. Localhost callbacks cannot be provisioned as public HTTP endpoints.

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
- `GET /user-links?slack_team_id=...&bot_id=...` lists workspace mappings. `POST /user-links?bot_id=...` links a Slack member ID to a selected user's Auth0 subject, with optional email/display name. `POST /user-links/me?bot_id=...` derives the current human's subject from their verified identity. Both writes require an enabled installation for the selected bot.
- `DELETE /user-links/{link_id}?bot_id=...` deactivates a mapping only within a workspace installed for that bot, including disabled installations for cleanup. All linking operations require tenant-admin permission; arbitrary Slack IDs cannot authenticate AgentFlow users.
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

Image models use the existing model catalog, tenant provider integrations, allowlists, and credential policy. Supported catalog entries are OpenAI GPT Image 1.5 and Google Gemini 3.1 Flash Image. Vision input support alone does not make a model capable of generating images.

Choose a tenant default in LLM settings or an override in the agent settings. Clearing the override restores tenant selection. If neither is selected, the tool chooses an available image-generation model using the tenant's existing provider configuration. An explicitly selected model with unavailable credentials or a disabled provider fails clearly; it does not silently switch providers. The agent's conversational model is independent of its image model.

The tool accepts `size`, `quality`, `aspect_ratio`, `background`, and `output_format`. Supported values and defaults come from the selected model's catalog capabilities; incompatible options fail before provider dispatch. Each call generates one image. Existing provider admission and durable usage settlement capture actual input, text/thinking output, and image-output token charges. Timeouts are not automatically retried.

The result includes `artifact_ids`, `image_file_id`, actual dimensions, model, and a ready-to-use `<artifact ref="art_ID" />` display reference. Agents can present the saved artifact again without generating another image, or compose references inside the existing `<gallery>` layout. File IDs can be reused by artifacts that accept normal attachment references. The SPA renders the stored image with its actual aspect ratio and authenticated download. The tool result gives the calling model structured references; it does not attach image pixels to the model's context.

`generate_image` is not automatically attached to every new agent. Assign it and the `generated_image` artifact through the existing agent catalog, or declare initial assignments in an extension manifest. Pic's assignments and prompt live in the Syncly extension.

Slack's native Markdown rendering handles bold, lists, links, and code in buffered replies as well as streamed replies. Native Markdown payloads follow Slack's documented 12,000-character limit; the complete answer remains in AgentFlow. Text replies stream normally. Once image generation starts, following response text stays buffered with the image so an introduction is not shown while its image is still uploading.

## Workers and configuration

Run the normal background worker for the batch and persistence outbox operations. No additional agent-specific worker or feature flag is required.

For Socket Mode, run `python scripts/run_slack_socket_worker.py` separately from web replicas. It discovers tenants using the normal tenant discovery rules and opens a connection per active bot with an app-level token. Profile/credential updates replace that bot's connection; disabling it stops the connection. The process accepts requests durably and does not initialize a second agent runtime.

Shared settings remain `SLACK_EVENT_MAX_AGE_SECONDS`, `SLACK_BROAD_MENTION_POLICY`, `SLACK_SOCKET_MODE_CONCURRENCY` (callback admission), `SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS`, and `SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS`. Store app secrets in the bot binding, rather than deployment environment variables. `SLACK_SIGNING_SECRET` and `SLACK_EVENT_TENANTS` remain specific to the original shared callback routes. Explicit tenant callback routes do not scan other tenants.

## Migration and release

Migration `0268_slack_bots` preserves the original app's encrypted credentials and installation identities in a default binding to its existing MainAgent. It scopes existing receipts, OAuth states, and threads to that binding, namespaces conversation origins without changing conversation IDs or owners, and upgrades pending outbox payloads.

Migration `0269_image_model_settings` adds nullable tenant-default and agent-override image model settings; existing agents retain automatic selection until configured.

Use a **strict maintenance** deployment: pause/drain old web, Socket Mode, and background workers before applying the migration, then start the matching new versions together. Old writers cannot insert into the new non-null bot ID columns. Drain or resolve interrupted paid provider attempts using the existing accounting runbook; do not automatically regenerate them.

A populated database cannot downgrade this migration by dropping bot data. Disable new bindings to stop use, preserve the database, and roll forward a correction. Test the upgrade against populated state before promotion.

Release verification covers separate text/image bots in the same workspace, duplicate commands, linked/unlinked users, disabled bots, existing-thread agent continuity, ordinary web-chat image generation, and upload retries that reuse stored media.

Image-loading regressions cover visibility before the provider wait, buffering of introductory prose, suppression of nested tool text, cleanup on failed or text-only execution, command-message reuse, and idempotent replacement after a lost Slack update acknowledgement.
