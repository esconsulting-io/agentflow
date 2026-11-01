# Integration ledger: `integration/syncly-2026-11`

Base: `origin/main` @ `00aca4de2cd255f48378777df569e7f8c48c6906` ([ES-734] Publish core alphas from feature-branch tags (#2004)).
Each PR is merged with a true merge commit (`git merge --no-ff refs/pr/<n>`), in the order listed.

| PR | Title | Merge commit | Verdict | Conflicts resolved | Tests run |
|---|---|---|---|---|---|
| #2009 | fix(deps): raise pypdf floor to 6.21.4 for crafted-PDF DoS advisories | `78343834fd9cf61c702a72c372033bfaa1e38839` | MERGE_AS_IS | `pyproject.toml`: main (#2002) already carried `pypdf>=6.21.4`; the only conflict was the PR's CVE comment line above the pin. Kept the comment and main's surrounding content. `uv.lock` merged clean (already resolved to pypdf 6.21.4 on main). | `uv sync --locked` (clean, no relock needed); ruff check + format; full `tests/unit` quick profile |
| #1944 | test: freeze collection-time heap so full GCs cannot stall test event loops | `f3db733db1bf6523b6d4b90451ca9b5627b53805` | MERGE_AS_IS | none | full `tests/unit` quick profile (exercises the `tests/conftest.py` gc.freeze hook) |
| #1990 | test: control lease time across cancelled SDK cleanup | `47518190abf31d6dbb3f74bda88600ef674e983b` | MERGE_AS_IS | none | `tests/integration/test_kb_source_creation.py` against ephemeral pgvector + Redis |
| #1992 | test: prepare Redis pool before budget contention proof | `607330b16ecdb19f5b197f5ffe81ef5f11670caa` | MERGE_AS_IS | none | `tests/integration/test_budget_redis_escrow_real_redis.py` against ephemeral pgvector + Redis |
| #1860 | Correct a saved memory without creating a duplicate | `1ddc18b6c7d7fc172f492c1a8260970a66a5c39b` | REBASE_ONLY | Conflicts (retired #1844 CI scaffold): `.github/workflows/code-reviewer.yml`, `tests/integration/api/test_usage_metrics.py` -> took main's version (`git checkout --ours`). Also reverted to main's version five auto-merged files that belong to the same retired scaffold and not to the memory feature: `.github/workflows/{api-contract-comment,api-contract-impact,ci,load-profiles}.yml` (`codex/**` branch filters) and `docs/code-reviewer.md` (describes the dropped `code-reviewer-report-<PR>` upload step). Net merge touches only memory feature files (9 files). | `tests/integration/test_memory_conditional_edit.py`, `tests/component/endpoints/test_memory_endpoint.py`, `tests/unit/tools/test_memory_tools.py`, `tests/unit/framework/test_memory_service.py`; full `tests/unit` quick profile |

## Verification on the merged branch

- `uv sync --locked`: OK (lockfile consistent; no `uv lock` run).
- `uv run ruff check .`: All checks passed. `uv run ruff format --check .`: 2717 files already formatted.
- `uv run alembic heads`: exactly one head, `0267_catalog_owner_activation` (none of the five PRs add migrations).
- Targeted touched tests (integration + component + unit above, with a disposable `pgvector/pgvector:pg16` + `redis:7` migrated via `alembic upgrade head` + `scripts/sync_system_catalog.py`): 140 passed, 0 failed.
- Full unit quick profile (`pytest tests/unit -m "not slow and not real_api and not live" --no-cov`): 12933 passed, 0 failed, 7 warnings in 150s (exit 0).

## Notes

- #1860 is marked REBASE_ONLY because its branch carries the retired #1844 CI scaffold history; the memory change itself merged cleanly and is taken whole. A rebase of `codex/lean-memory-edits` onto main dropping the scaffold commits would make it MERGE_AS_IS.
- #1990 and #1992 touch `tests/integration/*` only (no `tests/unit` files).
