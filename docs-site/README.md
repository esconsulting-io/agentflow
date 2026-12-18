# AgentFlow Docs

Mintlify-powered customer documentation for AgentFlow (lives under `docs-site/` in `esconsulting-io/agentflow`; internal engineering docs live in [`../docs/`](../docs/)).

## Structure

```text
├── docs.json                    # Mintlify config & navigation
├── introduction.mdx             # Landing page
├── quickstart.mdx               # Getting started guide
├── architecture.mdx             # System architecture overview
├── concepts/                    # Core concepts and extensibility surfaces
│   ├── agents.mdx
│   ├── guardrails.mdx
│   ├── tools.mdx
│   ├── toolkits.mdx
│   ├── mcp-servers.mdx
│   ├── integrations.mdx
│   ├── mentions.mdx
│   └── artifacts.mdx
├── guides/                      # How-to guides
│   ├── configuration.mdx
│   ├── decorators.mdx
│   ├── approval-workflows.mdx
│   ├── authentication.mdx
│   ├── multi-tenancy.mdx
│   └── deployment.mdx
├── api-reference/               # Complete public REST operation reference
│   ├── overview.mdx
│   ├── authentication.mdx
│   ├── guardrails/
│   ├── prompt-builder/
│   ├── tools/
│   ├── toolkits/
│   ├── mcp/
│   ├── integrations/
│   ├── mentions/
│   ├── artifacts/
│   └── resources/
└── sdk/                         # Python and TypeScript SDK docs
    ├── overview.mdx
    ├── python.mdx
    ├── javascript.mdx
    └── resource-index.mdx
```

## Local Development

Run the preview from `docs-site/` without a global install:

```bash
npx mintlify dev
```

The docs site will be available at `http://localhost:3000`.

## OpenAPI Spec

`docs-site/openapi.json` is a tracked copy of `../contracts/openapi/agentflow.openapi.json`. Run `make sdk-schema` (or `make sdk-gen`) from the repository root to regenerate and update both files together.

## Deployment

Docs are deployed automatically from `main` (`docs-site/` subdirectory) through the configured Mintlify integration.
