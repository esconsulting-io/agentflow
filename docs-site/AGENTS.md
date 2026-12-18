# AGENTS.md

## Project

This is the Mintlify customer documentation site for AgentFlow — a Python/FastAPI AI agent orchestration framework. The source framework lives at the repository root (`..`), and the root instructions are in [`../AGENTS.md`](../AGENTS.md).

## Stack

- **Mintlify** for docs hosting and rendering
- **MDX** (Markdown + JSX) for all doc pages
- **docs.json** controls navigation, theming, and site config

## Conventions

- All doc pages use `.mdx` extension with YAML frontmatter (`title`, `description`)
- API reference pages include an `api` frontmatter field (e.g. `api: GET /agents`)
- Navigation structure is defined in `docs.json`, not by file layout
- Use Mintlify components (`<Card>`, `<CardGroup>`, `<Tabs>`, `<Accordion>`) for rich content
- Code examples should cover Python first, then JavaScript where applicable
- Keep pages concise — prefer tables and code blocks over long prose

## File Layout

- `introduction.mdx`, `quickstart.mdx`, `architecture.mdx` — top-level getting started
- `concepts/` — core concept explainers (agents, tools, sub-agents, KBs, skills, streaming)
- `guides/` — how-to guides (config, decorators, approvals, multi-tenancy, deployment)
- `api-reference/` — REST endpoint docs grouped by resource
- `sdk/` — Python and JavaScript client SDK docs

## Development

Run commands from `docs-site/`:

```bash
mintlify dev    # local preview at localhost:3000
```

## Useful Commands

```bash
mintlify broken-links   # check for dead internal links
```
