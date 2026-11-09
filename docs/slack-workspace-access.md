# Slack workspace access and bot budgets

Enable workspace member access in an installed bot's Integrations panel after reconnecting Slack with `users:read` and `users:read.email`. This policy applies to all bots in that tenant/workspace; each bot needs the member-read scopes. Existing installations remain linked-account-only until enabled. Full active human workspace members can then make ordinary requests without a platform account. Bots, guests, removed members and members of other workspaces are rejected. Personal integrations require an optional connected account; workspace access never uses the installer's credentials.

Every Slack turn, including a linked member's request, charges the installed bot's canonical service principal. The tenant remains the shared funder. Each bot has a finite monthly cap, editable in Integrations or Cost & Budget; an override wins, otherwise it inherits the saved individual policy default or the platform individual default. Human-cap settings do not disable bot caps. The authenticated requester remains the actor. Durable provider evidence, image generation, settlement and recovery retain the captured bot payer. Bot identities survive reconnects and remain distinct when two bots use one agent.

Cost and Usage expose bot display names, spend and request counts. Cost includes active bots before their first request. Historical usage is not reassigned. Disabling workspace access stops new unlinked turns and pending unlinked file deliveries; linked users continue under bot budgets. Reconnecting does not reset a saved limit.

## Regression ownership

- `test_workspace_access_authorizes_unlinked_members_and_seeds_distinct_bot_budgets`: real policy/API persistence, scope prerequisite, bot cap save/reload, separate bot identities, no manual links and no personal credentials.
- `test_file_delivery_resumes_saved_upload_without_regenerating_and_rejects_relinked_user`: durable image/file retry for linked and unlinked members; disabling workspace access or changing requester identity stops delivery.
- `test_slack_bot_limit_survives_settlement_and_rebuild_with_human_caps_disabled`: concurrent bot admission, settlement, reconstructed counters, independent bots and the shared tenant ceiling.
- `test_captured_bot_payer_survives_queue_reload_and_cannot_cross_tenants`: saved payer snapshots and tenant/identity mismatch rejection.

The migration only adds an opt-in policy table. Roll back operationally by disabling workspace access; retain accounting evidence and saved limits.
