# CLAUDE.md - AgentFlow Evals

## Project
Eval dashboard for AgentFlow agent framework. Vite + React + TypeScript + shadcn/ui frontend, Cloudflare Workers API backed by D1.

## Quick Start
```bash
cd evals/dashboard
npm install
npm run dev:worker    # Full-stack local dev (Wrangler)
npm run dev           # Frontend only (Vite)
npm run deploy        # Build + deploy to Cloudflare
```

## Architecture
- **Frontend**: SPA in `src/` — React Router, shadcn components, Recharts for charts
- **Backend**: Single Workers entry point at `src/worker.ts` — all API routes in one file
- **Database**: D1 (SQLite). Schema in `schema.sql`. 5 tables: datasets, scenarios, turns, runs, scores
- **Static assets**: Served by Cloudflare Workers `assets.directory` config pointing to `dist/`
- **No Pages Functions**: Migrated from `functions/` to a single Worker. Do not recreate `functions/` directory.

## Key Files
| Path | Purpose |
|------|---------|
| `src/worker.ts` | Workers API — all /api routes (datasets, scenarios, runs, scores, import) |
| `src/lib/api.ts` | Frontend API client — typed fetch wrappers for all endpoints |
| `src/hooks/use-api.ts` | Generic data-fetching hook |
| `src/components/layout.tsx` | App shell with nav |
| `src/components/score-badge.tsx` | Color-coded score display components |
| `src/components/score-chart.tsx` | Recharts line chart for run quality trends |
| `src/pages/` | All page components (datasets, scenarios, runs, import) |
| `schema.sql` | D1 database schema |
| `wrangler.jsonc` | Cloudflare Workers config (D1 binding, assets) |
| `scripts/seed.sh` | Seed script to import from agentflow repo |

## Conventions
- **Formatting**: Default Vite/TypeScript config. No ruff here — this is a JS/TS project.
- **Imports**: Use `@/` alias for `src/` imports.
- **Components**: shadcn/ui in `src/components/ui/`, custom components in `src/components/`.
- **API pattern**: `src/worker.ts` handles routing via URL path matching. No framework — plain Request/Response.
- **D1 queries**: Raw SQL via `env.DB.prepare().bind().run/all/first()`. No ORM.
- **Types**: Shared types in `src/lib/api.ts`. Worker types are self-contained in `src/worker.ts`.
- **tsconfig**: `src/worker.ts` is excluded from `tsconfig.app.json` (uses CF Workers types, bundled by wrangler separately).

## Common Commands
```bash
npm run build                    # tsc + vite build
npm run dev:worker               # Full-stack local dev with D1
npm run deploy                   # Build + wrangler deploy

# D1
wrangler d1 execute agentflow-evals-db --local --file=schema.sql   # Local schema
wrangler d1 execute agentflow-evals-db --remote --file=schema.sql  # Remote schema

# Seed
./scripts/seed.sh remote         # Import agentflow eval datasets via API
```

## Relationship to AgentFlow
This dashboard lives inside the AgentFlow repo at `evals/dashboard/`. It consumes eval datasets from repo-root `eval_datasets/*.json` (import/export snapshots; hosted D1 is runtime source of truth). The Python pipeline at `scripts/eval/` produces scored TSV files uploaded via `POST /api/runs`. The meta-improvement loop (`scripts/meta_loop.py`) reads datasets such as `meta_benchmark` from the hosted dashboard.
