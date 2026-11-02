# Evals Rebuild 01: Baseline

## Checkout

- Base branch: `main`
- Base commit: `5a5f4779c9daa8ac328353d60be464c85dd7185f`
- Worktree: `/Users/justinswansburg/Syncly/Agents/agentflow-evals-rebuild-01`
- Existing eval checkpoint used only as reference: `d18705a8d7edb20e276c9dc9b6118cac3d64c727`

The baseline branch already contains an internal eval chat API, a local HTTP replay runner, built-in eval environments,
and a process-local environment registry. The rebuild should reuse those surfaces where their contracts are sound
rather than add another runner or registry.

For the rebuild, “fixture world” becomes “eval environment,” and “world session” becomes “eval session.” The eval must
use the existing tool registry and execution path. The environment supplies controlled data through the smallest
possible dependency seam at the external boundary of an existing tool; the existing tool performs reads and writes
normally. The harness seeds isolated data before a run and inspects final data afterward. There is no separate eval
data-change or dispatch system unless an existing production contract already requires one. “Sandbox” is deliberately
not the canonical name because the current implementation does not prove full process, storage, and network isolation.

Current `main` drives local replays from JSON arrays under `eval_datasets/local/`; each question is the
`turns[].user_message` field, with reference response and tool-call expectations beside it. The larger eval checkpoint
also proposed separate question/profile assets. PR1 uses the existing dataset format as the single source of truth;
the alternate format is not integrated.

## Baseline verification

Command:

```bash
uv run --locked pytest \
  tests/component/endpoints/test_internal_eval_endpoint.py \
  tests/unit/framework/test_eval_actor.py \
  tests/unit/framework/test_eval_context.py \
  tests/unit/framework/test_eval_accounts.py \
  tests/unit/framework/test_eval_environment_dispatcher.py \
  tests/unit/framework/test_eval_environment_extensions.py \
  tests/unit/framework/test_extensions.py \
  tests/unit/framework/test_content_paths.py \
  -m 'not slow and not real_api and not live' --no-cov -q
```

Result on the clean-main rebuild worktree: **189 passed, 1 warning, 17.78 seconds**.

The warning is the existing Starlette/httpx deprecation warning from the test environment.

## First runnable slice

PR1 should make one database-backed read-only eval turn reliable through the existing app. It should not attempt to
land the full eval platform, run coordinator, scorer, dashboard, or customer-specific GraphQL surface.

The first case is `wiki_launch_checklist` from `eval_datasets/local/demo_smoke.json`. Its page is seeded into the
existing `wiki_pages` table for an isolated eval actor. `load_wiki` must then execute through its ordinary registry,
schema, `ToolExecutor`, persistence, and response paths. The JSON environment may remain as reference data for later
fixture migration, but it must not supply the returned page for this case.

The local acceptance flow must be documented in the PR and must cover:

1. App startup from the rebuild branch.
2. Seeded eval data in the existing database schema.
3. One authenticated eval request through the production chat path.
4. The existing `load_wiki` implementation reading the seeded row rather than a dispatcher response.
5. A server-owned `experiment` origin on the persisted conversation so PostgreSQL does not classify it as a
   normal `user_chat`.
6. A replay result written by the existing local runner.

### Local acceptance commands

Apply migrations and seed an isolated principal. For the local bypass flow below, `--owner-mode dev-bypass` makes the
seed command use the same default principal as the development auth middleware. The seed command reads the demo eval
environment file only to obtain the page contents; the `load_wiki` tool still reads PostgreSQL during the run.

```bash
uv run alembic upgrade head
export TENANT=agentflow_eval_pr1
uv run python -m scripts.eval.seed_demo_data seed --tenant "$TENANT" --owner-mode dev-bypass
```

Start the local app using the repository's normal development command with `DEV_AUTH_BYPASS=true` and
`DEV_TENANT_NAME="$TENANT"`, then run the one-scenario replay through the internal eval route. The local bypass mode
does not mint or require M2M credentials. Do not pass `--eval-environment`; that would intentionally select the legacy
process-local dispatcher and would not exercise the database-backed path this PR proves.

```bash
uv run python -m scripts.eval.run \
  --dataset-file eval_datasets/local/demo_smoke.json \
  --scenario-id wiki_launch_checklist \
  --auth-mode dev-bypass \
  --output tmp/evals/pr1-wiki-launch.tsv
```

After inspecting the persisted `experiment` row and replay output, clean only the seeded page. The eval conversation is
deliberately retained as evidence; deleting it is a separate explicit database operation.

```bash
uv run python -m scripts.eval.seed_demo_data cleanup --tenant "$TENANT" --owner-mode dev-bypass
```

## Baseline observations to resolve in PR 1

- Existing endpoint tests mostly mock `_chat_with_agent_impl`; they do not prove a real application turn.
- The current `eval_environment_scope` causes `Tool._execute_with_retry()` to route most tools to the process-local fixture
  dispatcher. A green fixture-dispatch test is not proof that the production tool implementation works. PR1 must
  explicitly keep `load_wiki` on its normal implementation.
- The internal eval route now assigns a server-owned `experiment` origin and passes the request through the ordinary
  chat implementation. The component tests alone do not prove that persistence; the real PostgreSQL round-trip and
  local provider-backed replay below are the acceptance evidence for this slice.
- Existing local replay tooling is broad and dashboard-oriented; it should be reused or narrowed, not duplicated.
- Existing eval-environment context uses process-local `ContextVar` state and the dispatcher uses process-local caches.
  That is not sufficient proof for durable eval-session recovery and must not be presented as completed Phase 0 behavior.
- The current plan must define whether durable turn/evidence/usage persistence is Phase 0 or Phase 1 before the first
  behavior PR is complete.

## PR1 implementation status in this worktree

Implemented, but not yet committed:

- `app/endpoints/internal_evals.py` creates the experiment UUID at the internal route boundary.
- `app/endpoints/execution.py` forces the persisted conversation origin and ignores client origin fields for that route.
- `framework/database/base.py`, `framework/database/migration_models.py`, and
  `migrations/versions/0240_eval_attempt_origin.py` and `migrations/versions/0241_experiment_origin.py` define and
  persist the staged origin contract. `0240` follows PR #1530's `0239_remove_retired_detected_timezone` head and adds
  the first runnable origin; `0241` renames persisted rows to `experiment` and removes the old value.
- `app/endpoints/conversations.py`, `app/endpoints/chat_preparation.py`, and `framework/memory/auto_recall.py` keep
  experiments out of ordinary conversation listings, inbox counts, search, and memory recall by default.
- `eval_environments/demo/ENVIRONMENT.json` and `scripts/eval/seed_demo_data.py` define the clear PR1 seed source and
  seed/clean the existing wiki table with changed-row protection.
- `scripts/eval/run.py --auth-mode dev-bypass` targets `/internal/evals`, skips only the unavailable GraphQL preflight,
  and leaves debug-only trace persistence disabled so the replay follows the normal chat persistence path.
- `tests/integration/test_experiment_origin_persistence.py` covers the real PostgreSQL origin round-trip when a
  database is configured; focused component/unit coverage is runnable without one.

The implementation intentionally does not pass `X-AgentFlow-Eval-Environment` in the first database-backed case. The
legacy process-local environment dispatcher remains in the repository for existing evals and is not claimed as part of this
PR's production-equivalent path. Renaming and replacing that legacy system belongs to the later durable environment
stage after this first slice is manually accepted.

Current verification in this worktree: the focused component/unit gate passed **368 tests with one existing
Starlette/httpx deprecation warning**, the real PostgreSQL origin round-trip passed, Ruff passed, and the disposable
database reached `0241_experiment_origin` as its only Alembic head. The provider-backed local replay passed with the
primary `.env` OpenAI key: preflight authenticated OpenAI, one `wiki_launch_checklist` turn completed through
`/internal/evals/{agent_id}/chat`, `load_wiki` returned the seeded PostgreSQL page, the runner wrote TSV/log/trace
sidecars, and the persisted conversation had `origin_type=experiment` with a server UUID. Cleanup left zero seeded
wiki rows and the disposable PostgreSQL/Redis services were removed; shared services were left running.

The core-only checkout still logs two environment limitations during manual startup: Slack availability has no Syncly
extension provider, and budget enforcement is disabled because the disposable tenant is not enrolled for the current
month. Neither affected this wiki scenario, but neither is production-equivalent evidence for the corresponding
extension or budget contracts.
