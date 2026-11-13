# AgentFlow documentation

Start with the [README](../README.md): it gets a local stack running and sends a first chat.

## Concepts

- [Architecture](architecture.md): a request end to end, from routing and auth to streaming, tool dispatch, and
  persistence, with the source files that own each step.
- [Concepts](../CONCEPTS.md): definitions of the domain terms (knowledge bases, sources, scopes, budgets).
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
- [Citation markup guardrail](guardrails/citation-markup.md).
- [Improving an evaluation in Agent Lab](evaluation-improvements.md).

## Integrations

- [MCP catalog](mcp-catalog.md) and [MCP OAuth for clients](mcp-oauth.md).
- [Slack bots](slack-agent.md) and [Slack workspace access](slack-workspace-access.md).
- [Microsoft Teams](integrations/teams.md).
- [Google Gemini prompt caching](gemini-prompt-caching.md).

## Running AgentFlow

- [Deployment](deployment.md): Docker and container deployments, process roles, environment matrix, readiness.
- [Troubleshooting](troubleshooting.md): common startup, migration, auth, and streaming failures.
- [Admin authentication providers](admin-auth-providers.md).
- [Packaging and releases](releasing.md).
- [System KB operations](system-kb-operations.md) and [KB creation operations](kb-creation-operations.md).
- [Database query telemetry](database-query-telemetry.md).
- [Provider pricing verification](provider-pricing-verification.md).
- [Background-maintenance alerts](runbooks/background-maintenance.md) and
  [guardrail provider deadlines](operations/guardrail-provider-deadlines.md).

## Contributing

- [Contributing guide](../CONTRIBUTING.md), [code of conduct](../CODE_OF_CONDUCT.md), and
  [security policy](../SECURITY.md).
- [Tests](../tests/README.md) and [migrations](../migrations/README.md).
