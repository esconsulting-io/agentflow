# Teams channel threads

Teams bots are configured per agent in the same Integrations tab as Slack.

1. Register a bot and an app in Microsoft Teams Developer Portal.
2. Enable the app's Team scope and declare the `ChannelMessage.Read.Group` resource-specific permission. Current Teams app manifests also require `"supportsChannelFeatures": "tier1"` at the top level for installation. This integration's verified transport scope remains standard channels.
3. In the agent's Integrations tab, enter its bot name, Microsoft tenant ID, client ID and client secret. Save the connection.
4. Copy the displayed messaging endpoint into the bot's HTTPS endpoint configuration.
5. Install the app in the intended team and consent to its declared permission.
6. Connect your account in the agent's Integrations tab. The connected email must match the email Microsoft returns for your Teams membership. A tenant admin can enter a different Teams email when the AgentFlow and Microsoft accounts use different email addresses.
7. Mention the bot in a standard channel to begin a conversation. Subsequent replies in that thread continue it without another mention when Thread replies is enabled.

The saved conversation appears in Your Chats. Other enrolled members of that Teams thread receive editor access when they participate. Their requests execute with their own AgentFlow identity and budget. Connecting an account requires a human session. Configuration changes require tenant-admin access.

The callback validates Microsoft's signature, expiry, bot audience and signed connector URL before queuing work. The worker verifies the sender's Microsoft object ID and email through the connector. Client secrets are encrypted at rest and are never returned in configuration responses.

Each accepted activity has a stable job ID. Thread registration and job creation commit together. Thread turns execute in arrival order, including a reply received while the opening turn is queued. Duplicate delivery does not repeat a completed turn. An interrupted processing attempt follows the existing fail-on-stale policy, preventing an automatic replay of paid or external actions.

Only standard team channel threads are supported by this integration. Direct messages, group chats, attachments and private channels require separate transport support.
