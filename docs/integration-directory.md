# Integration suggestions

`integration_directory` lists enabled Connections providers and approved installable MCP catalog entries, plus available custom MCP servers. Explicit service identifiers give Connections precedence over the corresponding MCP entry; both installation paths remain available in Settings. MCP catalog provenance is recorded at installation and backfilled only for exact historical catalog name/endpoint pairs.

Preference affects suggestions, not recovery of an integration already in use. Concrete MCP failures, owned cards, member attention and explicit Add actions can resolve an installed alternative even when its service has a preferred Connections provider. Suggestions still reject the hidden alternative, and uninstalled alternatives remain suppressed. Administrators can set a custom server's generic topic with `PATCH /api/v1/mcp-servers/{server_id}/directory` and `{"topic":"documents"}`; curated catalog topics are manifest-owned.

Directory metadata contains no account status. Its prompt cache is scoped by tenant, agent and per-run suggestion-tool eligibility. Committed MCP create, update, install, delete and topic changes invalidate the directory prompt. `GET /agents/{agent_id}/integrations/states` resolves current assignment, role, account, grant and failure evidence without caching it. The resolver uses at most seven SQL reads regardless of directory size.

`suggest_integrations` accepts one to three exact directory IDs and a generic topic. It persists the request and authenticated follow-up context before emitting `integration_action`. One card per root turn/origin and one proactive card per conversation are enforced under a transaction lock. Repeated states are suppressed per member. One SQL projection returns the rate-limit flags and at most three latest requested-entry states; history payloads are not loaded into the application. Dismissal requires the request owner. Unattended human work records attention evidence and returns a Settings instruction without an interactive card or follow-up.

Failure evidence belongs to `(user_id, agent_id, entry_id)`. Authentication failures do not increment outage counters. A later transport/protocol failure cannot overwrite unresolved authentication evidence or pretend it was observed again. A successful read clears transient failures for that agent but cannot erase a missing write permission. Reauthorization clears missing capabilities only when the actual grant contains every recorded requirement.

The additive `0442_integration_action_requests` migration creates request and failure tables, MCP directory metadata and the OAuth projection grant fence. Downgrade removes these additions and their suggestion history; existing account credentials are retained.

Explicit outbound OAuth configuration is validated before process startup, and installed available OAuth servers require valid callback/completion configuration before tenant pre-warm can become ready. OAuth installation/create admission validates the same contract; explicit health/docs-only startup remains available.

## Regression coverage

`tests/integration/test_integration_directory.py` uses a migrated disposable tenant and real provider manifests, tool registration, credential rows and HTTP routes. It protects directory deduplication, the role/state action matrix, constant query count at one versus twenty servers, durable offer/dismissal ownership, duplicate and proactive limits, cache isolation in both agent orders, and member/agent failure isolation.

The opt-in `real_api` cases accept only an explicitly supplied `INTEGRATION_QUALIFICATION_OPENROUTER_KEY`. They exercise automatic model choice for indirect document/issues requests, dispatch the real tool, and assert exactly one durable card across repeated dispatch. They use the funded disposable-tenant fixture and never autoload dotenv files. `INTEGRATION_QUALIFICATION_MODEL` can select the provider model. The complete real-agent Add/outbox/resume/source-lookup journey and sanitized command are documented in `docs/integration-live-qualification.md`.
