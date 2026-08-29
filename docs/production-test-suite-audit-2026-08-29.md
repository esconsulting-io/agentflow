# AgentFlow Core Production Test-Suite Audit

Date: 2026-08-29
Base: `es/main` / `8d551108a483114f9eda92bbe013e6a0f3a715fd`
Scope: AgentFlow backend runtime, PostgreSQL/Redis integrations, CI selection, and test contracts.

The audit ran in an isolated worktree. The dirty primary checkout was not modified.

## Baseline

The authoritative blocking command is `scripts/run_ci_tests.sh`; it selects the same component, E2E, API, integration, and unit paths used by CI and turns selected runtime skips into failures.

| Run | Result | Duration | Finding |
| --- | --- | --- | --- |
| No services configured | 52 failed, 13,877 passed, 523 errors, 6 deselected, 2 warnings | 10:56 | Missing PostgreSQL/Redis prerequisites were discovered only after collection and partial execution. |
| Disposable migrated tenant, before changes | 2 failed, 14,450 passed, 6 deselected, 7 warnings | 11:38 | Goal continuation used a disabled Redis path and a tenant not enabled by the goal feature policy; queued-tool cancellation was timing-dependent. |
| Disposable migrated tenant, after behavioral changes | 14,453 passed, 0 failed/errors, 0 runtime skips, 6 deselected, 7 warnings | 8:48 | Full blocking selector green. The extra passing case is the new CI-preflight contract test. A later warning-only mock cleanup was verified separately with `-W error::RuntimeWarning`. |

The first run is an environment-boundary failure, not a green baseline. The second run is the behavioral baseline used for the targeted repairs. PostgreSQL and Redis were local disposable services; the tenant database was migrated and bootstrapped before execution.

## Iteration-speed measurements

The suite has two different performance profiles: the complete blocking gate is
service-backed and serial in one shard, while deterministic unit/component
tests can use the existing two-way CI partition.

| Measurement | Result | Interpretation |
| --- | --- | --- |
| Unit/component collection | 13,563 tests collected; 11.23s process wall, 5.19s pytest time | Collection is not the bottleneck. |
| Existing full blocking JUnit | 14,453 cases; 517.75s summed testcase time; 528.23s process wall | The sum is diagnostic only; serial fixtures and teardown add the difference. |
| CI unit shard 0, before fixture fix | 5,536 passed; 214.21s process wall | The shard was dominated by model-catalog fixture source leakage. |
| CI unit shard 1, before fixture fix | 7,067 passed; 93.10s process wall | Hash-only partitioning is visibly imbalanced, but one run is not enough to rewrite the assignment. |
| Local parallel target after changes | 5,536 + 7,067 passed; 4:01 process wall; zero failures/skips | Validates the target and fail-fast wiring. It is not claimed as a stable speed improvement because subprocess/import timings varied materially between runs. |

The most expensive blocking behavior by summed testcase time is concentrated in
12 batch-claim migration tests (84.50s), four execution-charge persistence
tests (39.49s), and five provider-dispatch crash-boundary tests (31.08s). These
are real PostgreSQL/process-recovery contracts, so deleting or downgrading them
would reduce release confidence. The highest individual local unit/component
hotspot was the model-catalog endpoint file: its fixture left Bedrock pricing
live, causing network-dependent delays in the full shard. Stubbing that source
reduced the isolated 24-test pair from 25.83s pytest time to 6.71s, with all 24
tests still passing.

The plain direct unit/component command is not an authoritative green baseline:
without the CI shard environment it ran 13,529 tests in 6:03 with 23 known
Anthropic contract failures. The same contract file passes in both CI shard and
blocking environments. The local workflow now makes the intended profiles
explicit: `make test-quick` stops at the first unit failure, and
`make test-unit-parallel` runs the two non-serial CI partitions concurrently
with separate reports and `-x`. The latter is a feedback shortcut, not a
replacement for `make test-ci-local` or the serial database/security gate.

## Production flow and contract matrix

| Flow | Producer -> boundary -> consumer | Evidence retained |
| --- | --- | --- |
| Chat request and TTFT | Auth/request middleware -> `app/endpoints/execution.py` -> agent metrics and streamed result | `tests/unit/endpoints/test_chat_ttft_plumbing.py`, execution-metrics tests, M7 mutation |
| LLM dispatch and billing | model/request snapshot -> LiteLLM adapter -> usage outbox, charge envelope, ledger, visible error | component LLM tests, `tests/integration/test_provider_cost_persistence.py`, M25-M27 mutations |
| Tool/MCP execution | catalog/assignment -> schema projection and reauthorization -> executor/remote client -> tool result and trace phases | `tests/unit/framework/test_mcp_runtime.py`, tool-selection integration, `test_dispatch_tool_trace_phases.py` |
| History and compaction | persisted conversation parts -> bounded history/cache rebuild -> provider request | history ceiling, prefix-stability, cache-invalidation, and compaction tests; M4/M9/M14/M18/M22 |
| Scoped runtime authorization | runtime-auth exchange -> signed effective-config digest -> scoped runtime/resource lookup | `tests/unit/endpoints/test_runtime_auth.py`, `tests/unit/framework/test_scoped_runtime.py`, KB lifecycle integration |
| Goal continuation | internal eval endpoint -> durable wait/job -> Redis callback -> continuation turn and review artifact | `tests/integration/test_internal_eval_goal_turn_persistence.py` now exercises real Redis and the configured tenant |
| Knowledge-base lifecycle | endpoint/owner registry -> persisted capability/manifest -> pgvector search and serialized result | `tests/integration/test_kb_capability_lifecycle.py`, KB creation/search seam tests |
| Database/bootstrap/package | migration/bootstrap/catalog files -> PostgreSQL/runtime registry/package contents | migration integration suite, OpenAPI smoke tests, packaging-hygiene tests, package build |

## Existing-test decisions

The inventory contains 1,056 test-support files and 993 `test_*.py` modules after the new preflight test (992 before the change). The classification outcome is:

- KEEP: all existing test modules whose assertions cover runtime behavior, persistence, authorization, failure states, concurrency, migration semantics, packaging safety, or externally consumed artifacts.
- REWRITE: the queued-tool cancellation test, the goal-turn persistence test, and the lifespan catalog test. Each now reaches the relevant seam deterministically: hard cancellation is separated from cooperative cancellation, goal continuation restores real Redis and the active tenant policy, and the synchronous catalog loader uses a synchronous mock.
- DELETE: none. The reviewed static checks (migration source contracts, packaging manifests, Docker/runtime content, and pinned safety rules) protect artifacts consumed outside the test process. They are not tautological implementation checks.
- REPLACE: none. The missing-service path is covered by a new subprocess contract test for the CI wrapper, which fails before pytest and creates no report directory; no existing behavioral test was replaced.

Mocks remain only at genuine external or hard-to-reproduce boundaries such as provider responses, secret/HTTP clients, and database failure injection. Tests that use them still assert the resulting persisted state, request payload, user-visible error, or lifecycle transition. No reviewed critical-path test passes merely because a mock returned the configured fixture, checks only object existence/call count, or derives its expected value from the implementation under test.

## Mutation evidence

The existing mutation catalog was run against a green targeted baseline. Ten representative mutations were caught:

`M4-ttft-overwrite`, `M7-drop-request-stamp`, `M9-false-compaction-progress`, `M14-artifact-ids-eviction`, `M18-guard-skips-remeasure`, `M22-reasoning-provenance-fence`, `M25-ceiling-fallback-removed`, `M26-month-spend-drops-pending`, `M27-charge-digest-not-fenced`, and `M28-month-spend-counter-narrow`.

Result: **10/10 caught**. The mutation runner restored every source file byte-for-byte.

## Changes

- `scripts/run_ci_tests.sh` now fails fast with exit code 2 for `all` and `serial` shards when `DATABASE_URL`, `TENANT`, or `REDIS_URL` is absent. Unit shards remain service-free.
- `tests/unit/scripts/test_run_ci_tests_environment.py` pins the preflight contract and verifies pytest is never started without prerequisites.
- `tests/integration/test_internal_eval_goal_turn_persistence.py` fails when Redis is unavailable instead of silently testing a no-delivery path, restores the real shared Redis client after the ordinary-test isolation fixture, and includes the disposable tenant in the explicitly enforced goal feature policy.
- `tests/unit/framework/test_dispatch_tool_trace_phases.py` makes the hard-cancel branch deterministic and keeps the cooperative cancellation error contract separately covered.
- `tests/unit/app/test_lifespan_config.py` uses `MagicMock` for the synchronous catalog snapshot loader and asserts that call, removing an unawaited-coroutine warning.
- Model-catalog endpoint and completeness fixtures stub the Bedrock pricing source; the dedicated Bedrock source tests remain responsible for that integration contract.
- `make test-quick` now excludes performance-marked tests and stops at the first failure. `make test-unit-parallel` runs the existing two CI unit/component partitions concurrently with separate reports and fail-fast behavior.

Net code/test change: 116 added lines, 8 removed lines, including the 32-line preflight test; no runtime application code changed.

## Verification

- `scripts/run_ci_tests.sh` on a clean disposable tenant before the final warning-only mock cleanup: 14,453 passed, 0 failures/errors, 0 selected runtime skips, 6 deselected.
- Focused repaired tests: goal continuation 2 passed; dispatch trace phases 18 passed; KB lifecycle 7 passed; budget sequence 7 passed; lifespan module 46 passed with `-W error::RuntimeWarning`; CI preflight/sharding 10 passed.
- Speed-focused regression set after the fixture and runner changes: 89 passed, including the wrapper preflight, model-catalog pair, lifespan, and dispatch trace tests; the direct blocking preflight check returned 2 without creating a report directory.
- `make test-unit-parallel`: both existing partitions passed (12,603 selected tests, 0 failures, 0 runtime skips) and emitted separate JUnit reports.
- Mutation gate: 10/10 caught; baseline 63 passed.
- Ruff check and format check: passed for all changed Python files.
- `bash -n scripts/run_ci_tests.sh` and `git diff --check`: passed.
- Pyright: 0 errors across 737 files; 879 existing warnings.
- Unconditional-skip policy: passed with 0 allowlisted unconditional skips.
- `uv lock --check`: passed.
- `uv build --out-dir /tmp/...`: source distribution and wheel built successfully.

No deployment, infrastructure, image-publish, or live-environment action was performed. AgentFlow has no separate release-metadata gate analogous to a plugin marketplace; package build and lock validation are the applicable release-adjacent checks.

## Residual risks

- The full gate still reports external-library deprecation warnings from Starlette/httpx and PyMuPDF/SWIG; these are not test failures.
- Pyright has 879 pre-existing warnings despite zero errors; they remain a separate cleanup track.
- The package build emits setuptools warnings for absent `knowledge_bases` package-data globs; the artifact still builds, but the packaging intent should be reviewed if those directories are expected to ship.
- The blocking wrapper validates explicit prerequisite configuration, while service reachability and migration currency remain enforced by the selected integration tests and CI service setup.
- Budget recovery tests assume a fresh serial scratch database. Reusing a database after an interrupted run can leave dependent budget rows that make their broad pre-clean fail; use a newly provisioned disposable tenant rather than a global purge, because unrelated goal and knowledge tests share the serial database contract.
