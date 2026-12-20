# AgentFlow documentation

Start with the [README](../README.md): it gets a local stack running and sends a first chat.

## Concepts

- [Architecture](architecture.md): a request end to end, from routing and auth to streaming, tool dispatch, and
  persistence, with the source files that own each step.
- [Concepts](concepts.md): definitions of the domain terms (knowledge bases, sources, scopes, budgets).
- [Understanding AgentFlow](nontechnical_documentation.md): the vocabulary and user-visible behavior in plain
  language.
- [Context surfaces](context-surfaces.md): where model-visible context lives and how long it lasts.
- [Root-turn ownership](root-turn-ownership.md): how one conversation runs one root turn at a time.

## Building agents and content

- [Extending AgentFlow](extending.md): extensions, the runnable hello example, adding an agent, and every content
  and code extension point.
- [Agent resource dependencies](agent-resource-dependencies.md): which tools, skills, and artifacts an agent's
  selections pull in.
- [Custom artifact authoring](custom-artifact-authoring.md), [artifact calls](artifact-calls.md),
  [reading saved artifacts](artifact-reading.md), and [artifact view controls](artifact-view-controls.md).
- [Spreadsheet artifacts](spreadsheet-update-mvp.md): formula-driven spreadsheets.
- [Knowledge search preferences](automatic-kb-search.md): automatic retrieval versus KB tools.
- [PowerPoint attachments and vision](pptx-attachments-and-vision.md).
- [Memory system](memory-system-design.md): saved memory, recall, and the personal wiki.
- [Scope references](scope-references.md): checking whether a scope still owns records.
- [Route authorization policies](route-authorization.md): the policy registry every mutating route declares.
- [Improving an evaluation in Agent Lab](evaluation-improvements.md).

## Integrations

- [MCP catalog](mcp-catalog.md) and [MCP OAuth for clients](mcp-oauth.md).
- [Slack bots](slack-agent.md) and [Slack workspace access](slack-workspace-access.md).
- [Microsoft Teams](integrations/teams.md).
- [Google Gemini prompt caching](gemini-prompt-caching.md).

## Running AgentFlow

- [Deployment](deployment.md): Docker and container deployments, process roles, environment matrix, readiness.
- [Table retention](table-retention.md): how each tenant table stops growing, for sizing self-hosted storage (generated).
- [Where LLM spend is stored](llm-spend.md): the usage ledger is the source of truth; caches, projections and how to rebuild them.
- [Troubleshooting](troubleshooting.md): common startup, migration, auth, and streaming failures.
- [Authentication](authentication.md): trusted OIDC/JWKS issuers, tenants, custom claims and migrating from
  `AUTH0_*`.
- [Admin and machine authentication providers](admin-auth-providers.md).
- [Chat-only members](chat-only-members.md): limit a tenant's members to chatting, for a shared or public login.
- [Packaging and releases](releasing.md).
- [System KB operations](system-kb-operations.md).
- [KB chunks without a source-object key](kb-unkeyed-chunks.md): how migrations carry them, and the read-only pre-promotion audit.
- [Database query telemetry](database-query-telemetry.md).
- [Supervised background workers](supervised-workers.md): how worker loops are restarted, time-boxed per tenant,
  and backed off.
- [Observability backends](observability.md): metrics, traces and LLM spans without a required vendor; the
  optional Datadog extra and the per-signal switches.
- [Provider pricing verification](provider-pricing-verification.md).

## Contributing

- [Contributing guide](../CONTRIBUTING.md), [code of conduct](../.github/CODE_OF_CONDUCT.md), and
  [security policy](../.github/SECURITY.md).
- [Tests](../tests/README.md) and [migrations](../migrations/README.md).
