# AgentFlow Evals

Eval system for AgentFlow: a Python replay/judge pipeline plus a hosted dashboard for datasets, scenarios, and run history.

## Layout

| Path | Purpose |
|------|---------|
| [`dashboard/`](dashboard/) | Cloudflare Worker + React dashboard (D1-backed datasets and scores) |
| [`../scripts/eval/`](../scripts/eval/) | Python CLI: run → judge → upload → report |
| [`../eval_datasets/`](../eval_datasets/) | Local import/export snapshots (gitignored; hosted dashboard is source of truth) |

## Python pipeline

From the repo root:

```bash
uv run python -m scripts.eval.run --dataset meta_benchmark --tag local_test --output tmp/evals/results.tsv
uv run python -m scripts.eval.judge --dataset meta_benchmark --results tmp/evals/results.tsv --output tmp/evals/scored.tsv
uv run python -m scripts.eval.upload --scored tmp/evals/scored.tsv --dataset-id meta_benchmark --tag local_test --commit $(git rev-parse --short HEAD)
```

Override the dashboard API base with `EVALS_DASHBOARD_URL` (default: production hosted worker).

Scheduled runs are configured in [`.github/workflows/scheduled-evals.yml`](../.github/workflows/scheduled-evals.yml).

## Dashboard

See [`dashboard/README.md`](dashboard/README.md) for local dev, D1 setup, and deploy.

Quick start:

```bash
cd evals/dashboard
npm install
npm run dev:worker
```

Health check after deploy:

```bash
curl https://agentflow-evals.syncly-prod.workers.dev/api/health
# {"ok":true}

# Authenticated detail (optional):
# curl -H "Authorization: Bearer $EVALS_API_TOKEN" \
#   "https://agentflow-evals.syncly-prod.workers.dev/api/health?detail=1"
# # {"ok":true,"service":"agentflow-evals","repo":"agentflow"}
```
