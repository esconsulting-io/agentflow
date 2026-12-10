# Manual diagnostic suites

These programs exercise live servers or external providers and are intentionally outside pytest collection. They are diagnostic probes, not deterministic CI coverage.

Run them from the repository root after configuring the prerequisites documented at the top of each file:

```bash
uv run python scripts/manual/api_comprehensive.py
uv run python scripts/manual/count_legacy_wiki_pages.py
uv run python scripts/manual/customer_toolkit_performance.py --profile all
uv run python scripts/manual/kb_adversarial_relevance.py --allow-live-mutations
uv run python scripts/manual/kb_enrichment.py
uv run python scripts/manual/mcp_live_smoke.py
uv run python scripts/manual/memory_semantic_recall.py
uv run python scripts/manual/production_readiness.py
uv run python scripts/manual/real_end_to_end.py
uv run python scripts/manual/real_llm_integration.py
uv run python scripts/manual/responses_api_integration.py
```

Probe prerequisites:

- `count_legacy_wiki_pages.py`: `DATABASE_URL` and the tenants to inspect (`TENANT`, `TENANT_NAMES`, or
  database discovery). Read-only; prints per-owner counts of personal Wiki pages in `wiki:unpartitioned:v1`.
- `customer_toolkit_performance.py`: the `sugarbun` package and CLI. Optional profile sizing uses
  `CUSTOMER_TOOLKIT_PERF_SMALL_CALLS`, `CUSTOMER_TOOLKIT_PERF_BURST_CALLS`,
  `CUSTOMER_TOOLKIT_PERF_BURST_CONCURRENCY`, `CUSTOMER_TOOLKIT_PERF_SCALE_CALLS`,
  `CUSTOMER_TOOLKIT_PERF_SCALE_MODULES`, `CUSTOMER_TOOLKIT_PERF_SCALE_CONCURRENCY`, and
  `CUSTOMER_TOOLKIT_PERF_TIMEOUT_SECONDS`.
- `kb_adversarial_relevance.py`: a live `AGENTFLOW_BASE_URL` with a real embedding provider and
  optional `EVAL_AUTH_TOKEN` or `EVAL_M2M_TOKEN`. The required flag acknowledges its disposable KB writes.
- `kb_enrichment.py`: `OPENAI_API_KEY`.
- `mcp_live_smoke.py`: `DATABASE_URL`, a migrated `AGENTFLOW_LIVE_MCP_TENANT` (default `agentflow`), and
  network access to the public MCP endpoints.
- `memory_semantic_recall.py`: `DATABASE_URL`, `TENANT`, and a configured embedding provider.
- `responses_api_integration.py`: one or more of `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`.
- `gemini_prompt_cache.py`: `GEMINI_API_KEY` or `GOOGLE_API_KEY` for two direct synthetic Gemini requests that report implicit-cache usage.

Do not move a manual probe into `tests/` merely to make it visible in a test report. Extract each deterministic contract into a focused pytest test with controlled dependencies; keep provider and live-environment diagnostics here.
