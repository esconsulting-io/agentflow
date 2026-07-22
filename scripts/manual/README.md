# Manual diagnostic suites

These programs exercise live servers or external providers and are intentionally outside pytest collection. They are diagnostic probes, not deterministic CI coverage.

Run them from the repository root after configuring the prerequisites documented at the top of each file:

```bash
uv run python scripts/manual/api_comprehensive.py
uv run python scripts/manual/production_readiness.py
uv run python scripts/manual/real_end_to_end.py
uv run python scripts/manual/real_llm_integration.py
```

Do not move a manual probe into `tests/` merely to make it visible in a test report. Extract each deterministic contract into a focused pytest test with controlled dependencies; keep provider and live-environment diagnostics here.
