# AGENTS.md

## Project

This is the unified documentation home for AgentFlow — a Python/FastAPI production AI agent orchestration framework. The source framework lives at the repository root (`..`), and the root instructions are in [`../AGENTS.md`](../AGENTS.md).

Both the published Mintlify documentation site (`.mdx` files) and internal engineering / generated reference docs (`.md` files) live under `docs/`. `docs/.mintignore` excludes `.md` files, `engineering/`, `integrations/`, `operations/`, `testing/`, `scripts/`, `tests/`, and `.cursor/` from Mintlify publishing so both live side by side without collisions.

## Stack

- **Mintlify** for docs hosting and rendering (`docs.json`)
- **MDX** (Markdown + JSX) for all published site pages (`.mdx`)
- **Markdown** (`.md`) for internal engineering specs, ADRs, and CI-generated reference tables
- **OpenAPI** (`openapi.json`) synced from `../contracts/openapi/agentflow.openapi.json` via `make sdk-schema`

## Conventions

- All published Mintlify pages use `.mdx` extension with YAML frontmatter (`title`, `description`, and optional `sidebarTitle`, `keywords`)
- API reference pages include an `api` or `openapi` frontmatter field
- Navigation structure is defined in `docs.json`, not by file layout; every `.mdx` file must be listed in `docs.json`
- Use Mintlify components (`<Card>`, `<CardGroup>`, `<Columns>`, `<Tabs>`, `<Accordion>`, `<Steps>`, `<Note>`, `<Warning>`, `<Tip>`) for rich content
- Use root-relative links without file extensions for internal Mintlify links (`/concepts/agents`, not `../concepts/agents.mdx`)
- All Python extension examples must import only from the public Extension API (`agentflow_core.extensions`, `agentflow_core.extensions.api.*`, `agentflow_core.app.extension_api`, `agentflow_core.app.extension_artifacts`)
- All HTTP operation references (`GET /api/v1/...`) in `concepts/` and `guides/` must exist verbatim in `openapi.json`
- Never reference customer-specific or non-core concepts (enforced by `scripts/audit_navigation.py`)

## File Layout

- `introduction.mdx`, `choose-your-path.mdx`, `quickstart.mdx`, `use-cases.mdx`, `architecture.mdx`, `ai-agents-guide.mdx` — top-level onboarding, use cases, architecture, and AI-agent consumption guide
- `getting-started/` — no-code workspace walkthroughs and web app guide
- `concepts/` — deep concept explainers (agents, tools, sandboxes, artifacts, knowledge bases, skills, memory, wiki, goals, streaming, models, guardrails, approvals, mentions, MCP, integrations, versioning, batches)
- `guides/` — operational, testing/eval, channel, and extension authoring guides
- `api-reference/` — complete public REST API reference backed by `openapi.json`
- `sdk/` — Python SDK, TypeScript SDK, and CLI documentation
- `*.md`, `engineering/`, `integrations/`, `operations/`, `testing/` — internal engineering specifications, runbooks, and CI-generated references

## Development

Run commands from `docs/`:

```bash
npx mintlify dev             # local preview at http://localhost:3000
npx mintlify broken-links    # check for dead internal links
npx mintlify validate        # validate MDX, frontmatter, and docs.json
```

Run audit scripts from the repository root:

```bash
python docs/scripts/audit_navigation.py
python docs/scripts/audit_core_guides_contract.py
python -m unittest discover -s docs/tests -v
```
