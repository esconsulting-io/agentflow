# AgentFlow Documentation

This directory (`docs/`) is the single home for all AgentFlow documentation:

- **Published Mintlify documentation site (`.mdx`)** — user, builder, integrator, and operator documentation configured by [`docs.json`](docs.json) and deployed automatically from `main` (`docs/` subdirectory).
- **Internal engineering & generated reference docs (`.md`)** — contributor design documents, architecture decision records, operational runbooks, and CI-generated reference tables, excluded from Mintlify publishing via [`.mintignore`](.mintignore).

Start with the [README](../README.md) to get a local stack running (`make up` or `make local`) and send your first chat.

## Local Mintlify Preview

Run the docs site preview from `docs/` without a global install:

```bash
cd docs
npx mintlify dev
```

The preview server runs at `http://localhost:3000`.

### Validation & Audits

```bash
# From docs/
npx mintlify broken-links
npx mintlify validate

# From repository root
python docs/scripts/audit_navigation.py
python docs/scripts/audit_core_guides_contract.py
python -m unittest discover -s docs/tests -v
```

### OpenAPI Spec Sync

`docs/openapi.json` is a tracked copy of [`../contracts/openapi/agentflow.openapi.json`](../contracts/openapi/agentflow.openapi.json). Run `make sdk-schema` (or `make sdk-gen`) from the repository root to regenerate and update both files together.

## Published Site Structure (`.mdx`)

```text
docs/
├── docs.json                    # Mintlify config, theme & navigation
├── openapi.json                 # Public v1 OpenAPI spec (synced via make sdk-schema)
├── introduction.mdx             # What is AgentFlow? (first-principles entry point)
├── choose-your-path.mdx         # Role-based routing
├── quickstart.mdx               # Local stack, Docker, REST, SDK, and CLI quickstart
├── use-cases.mdx                # Real-world architectures & use cases
├── architecture.mdx             # System architecture & request lifecycle
├── ai-agents-guide.mdx          # Guide for AI agents reading AgentFlow docs (llms.txt)
├── getting-started/             # No-code workspace walkthroughs & Vue web app guide
├── concepts/                    # Exhaustive core concepts (agents, tools, sandboxes, artifacts, KBs, goals, memory, wiki, models, MCP, integrations, etc.)
├── guides/                      # Guides (Agent Lab, evaluations, extensions, decorators, scopes, auth, config, Slack, Teams, observability, multi-tenancy, deployment, troubleshooting)
├── api-reference/               # Complete public REST API reference
└── sdk/                         # Python SDK, TypeScript SDK, and CLI documentation
```

## Internal Engineering & Reference Docs (`.md`)

### Architecture & Core Concepts

- [Architecture](architecture.md): end-to-end request trace from routing and auth to streaming, tool dispatch, and persistence, with owning source files.
- [Architecture decisions](architecture-decisions.md): accepted ADR register.
- [Concepts](concepts.md): domain vocabulary (knowledge bases, sources, scopes, budgets).
- [Understanding AgentFlow](nontechnical_documentation.md): plain-language vocabulary and user-visible behavior.
- [Context surfaces](context-surfaces.md): where model-visible context lives and how long it lasts.
- [Root-turn ownership](root-turn-ownership.md): how one conversation runs one root turn at a time.
- [Runtime authoring reference](runtime-authoring-reference.md): agent/tool contracts, decorator cheat sheet, and key-files source map.

### Building Agents, Extensions & Content

- [Extending AgentFlow](guides/extending-agentflow.mdx): generate an extension with `agentflow extension new`, chat with it, test it and build its image.
- [Write an extension by hand](guides/extensions/first-extension.mdx): runnable extension tutorial (executed in CI); the [extension reference](guides/extensions/descriptor.mdx) and the other `guides/extensions/` pages cover the complete `AgentFlowExtension` and `AgentFlowAPI` authoring reference.
- [Extension API v2](extension-api.md): versioned extension contract and qualification rules.
- [Agent resource dependencies](agent-resource-dependencies.md): tools, skills, and artifacts pulled in by agent selections.
- [Custom artifact authoring](custom-artifact-authoring.md), [artifact calls](artifact-calls.md), [reading saved artifacts](artifact-reading.md), and [artifact view controls](artifact-view-controls.md).
- [Spreadsheet artifacts](spreadsheet-update-mvp.md): formula-driven spreadsheets.
- [PowerPoint attachments and vision](pptx-attachments-and-vision.md).
- [Memory system](memory-system-design.md): saved memory, auto-recall, sleep-time curation, and personal wiki.
- [Scope references](scope-references.md): checking whether a scope still owns records.
- [Route authorization policies](route-authorization.md): policy registry declared by every mutating Core route.
- [Improving an evaluation in Agent Lab](evaluation-improvements.md) and [product evaluation CLI](product-evaluation-cli.md).

### Channels & Integrations

- [MCP catalog](mcp-catalog.md) and [MCP OAuth for clients](mcp-oauth.md).
- [Slack bots](slack-agent.md) and [Slack workspace access](slack-workspace-access.md).
- [Microsoft Teams](integrations/teams.md).
- [Google Gemini prompt caching](gemini-prompt-caching.md).

### Running & Operating AgentFlow

- [Configuration reference](configuration-reference.md): generated inventory of every configuration variable.
- [Deployment](deployment.md): Docker and container deployments, process roles, connection budget, environment matrix, readiness.
- [Table retention](table-retention.md): generated lifecycle classification for every tenant database table.
- [Where LLM spend is stored](llm-spend.md): source-of-truth usage ledger, projections, and backfill.
- [Troubleshooting](troubleshooting.md): concrete runbook for startup, migration, auth, and streaming failures.
- [Authentication](authentication.md): trusted OIDC/JWKS issuers, static keys, tenants, custom claims, and migrating from `AUTH0_*`.
- [Admin and machine authentication providers](admin-auth-providers.md) and [chat-only members](chat-only-members.md).
- [Packaging and releases](releasing.md) and [compatibility policy](compatibility.md).
- [System KB operations](system-kb-operations.md) and [KB chunks without source-object keys](kb-unkeyed-chunks.md).
- [Database query telemetry](database-query-telemetry.md), [supervised background workers](supervised-workers.md), and [observability backends](observability.md).
- [Provider pricing verification](provider-pricing-verification.md).
- [Tenant secrets recovery](operations/tenant-secrets-recovery.md).

### Contributing & Engineering Rules

- [Engineering rules](engineering/rules.md), [rules engine](engineering/rules-engine.md), and [adding a rule](engineering/adding-a-rule.md).
- [SDK generation](sdk-generation.md) and [API error contract](api-errors.md).
- [Contributing guide](../CONTRIBUTING.md), [code of conduct](../.github/CODE_OF_CONDUCT.md), and [security policy](../.github/SECURITY.md).
- [Tests](../tests/README.md) and [migrations](../migrations/README.md).
