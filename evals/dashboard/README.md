# AgentFlow Evals Dashboard

Dashboard for managing and tracking evaluation scenarios for AgentFlow. Lives in this repo at `evals/dashboard/`. Store eval datasets, run scored evaluations, visualize quality trends, and edit scenarios — all in one place.

The Python eval pipeline is at [`../../scripts/eval/`](../../scripts/eval/). See [`../README.md`](../README.md) for the full eval system overview.

## Stack

- **Frontend**: Vite + React + TypeScript + shadcn/ui + Recharts
- **Backend**: Cloudflare Workers (single `src/worker.ts` entry point)
- **Database**: Cloudflare D1 (SQLite)
- **Deployment**: Cloudflare Workers with static assets

## Getting Started

```bash
cd evals/dashboard
npm install
npm run build         # Build frontend
npm run dev           # Vite dev server (frontend only)
npm run dev:worker    # Wrangler dev (frontend + API + D1)
```

### D1 Setup

```bash
# Create the database (one-time)
wrangler d1 create agentflow-evals-db

# Paste the database_id into wrangler.jsonc

# Apply schema
wrangler d1 execute agentflow-evals-db --remote --file=schema.sql

# For local dev
wrangler d1 execute agentflow-evals-db --local --file=schema.sql
```

### Seeding Data

Import datasets from JSON snapshots under the repo-root `eval_datasets/` directory:

```bash
# Via API (requires running server)
./scripts/seed.sh remote

# Or import JSON directly via the /import page in the UI
```

### Auth and secrets

Write endpoints (`POST`/`DELETE` on datasets, scenarios, runs, and import) require auth when secrets are configured.

Supported credentials:

- `Authorization: Bearer <EVALS_API_TOKEN>`
- `CF-Access-Client-Id` + `CF-Access-Client-Secret` service token pair

Configure Worker secrets:

```bash
wrangler secret put EVALS_API_TOKEN
wrangler secret put CF_ACCESS_CLIENT_ID
wrangler secret put CF_ACCESS_CLIENT_SECRET
```

Local dev: copy `.dev.vars.example` to `.dev.vars`.

For browser mutations during local Vite dev, set `VITE_EVALS_API_TOKEN` to the same value as `EVALS_API_TOKEN`. Production deploys pass this at build time via GitHub Actions.

CORS: API responses omit `Access-Control-Allow-Origin` unless `EVALS_CORS_ORIGIN` is set (same-origin SPA needs none). Set it for cross-origin Vite/local clients.

Python eval scripts send `EVALS_API_TOKEN` and/or Cloudflare Access headers automatically through `scripts/eval/utils.py::build_dashboard_headers`.

### Deploy

```bash
npm run deploy        # Build + deploy to Cloudflare
```

## API Routes

All routes are under `/api/` and return JSON.

| Method | Route | Description |
|--------|-------|-------------|
| GET | `/api/health` | Public liveness (`{ok:true}`); `?detail=1` with write auth returns `service`/`repo` |
| GET/POST | `/api/datasets` | List or create datasets |
| GET/POST/DELETE | `/api/scenarios` | CRUD scenarios with turns |
| GET/POST | `/api/runs` | Create runs with bulk score upload |
| GET/POST | `/api/scores` | Query scores, compare runs, get summaries |
| POST | `/api/import` | Bulk import a JSON dataset |

## Pages

| Route | Page |
|-------|------|
| `/` | Dataset cards overview |
| `/datasets/:id` | Scenario table + run history chart |
| `/scenarios` | Global scenario browser with search |
| `/scenarios/:id` | Turn viewer, expected tools, score history |
| `/scenarios/:id/edit` | Scenario editor |
| `/runs` | All runs across datasets |
| `/runs/:id` | Per-scenario score breakdown with judge reasoning |
| `/import` | Upload or paste JSON to import |
