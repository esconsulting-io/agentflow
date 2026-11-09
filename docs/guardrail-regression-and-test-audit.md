# Guardrail database incident and regression audit

Date: 2026-07-30

## Outcome

The false PII block was caused by test data committed to a configured tenant database, not by the shipped PII policy. The process-level root cause was pytest automatically loading the developer `.env` before collection. That silently made `TENANT=syncly` and its `DATABASE_URL` available to every test module, including tests that connect directly instead of using the framework database registry. The same isolation failure produced committed writes in three guardrail integration surfaces:

1. `test_guardrail_settings_persistence.py` inherited the repository `.env`, selected `TENANT=syncly`, committed a custom PII policy and replacement message, and never restored them.
2. `test_subagent_guardrail_seeding.py` selected the same configured tenant, created agents and assignment rows, and only closed the database pool. Closing a pool does not delete committed rows.
3. `test_guardrail_catalog_upsert_refresh.py` wrote synthetic catalog rows into `DATABASE_URL` and depended on `finally` cleanup. A killed test process could bypass that cleanup.

The settings row was especially durable because bootstrap correctly preserves `is_custom=true` effective values while refreshing code-owned defaults. Once the test marked the row custom, later deploys could not converge it back to the safe shipped policy.

## Scope and repair

A local PostgreSQL cluster audit found 26 non-system databases. Ten had a guardrail catalog, and only these three matched the complete contamination fingerprint:

- `syncly`
- `agentflow_cache_audit_019fa650`
- `agentflow_debug_isolation_019fa650`

The repair matched all of the following before changing a row:

- slug `pii_detection`
- updater `guardrail-settings-integration-test`
- policy `Flag secrets and confidential identifiers.`
- replacement `Blocked for sensitive content.`
- `model`, `config`, and `cadence` still equal their defaults
- `is_custom=true`

All three rows were reset from their own `default_*` columns and attributed to `system:repair-guardrail-test-contamination`. The exact fingerprint now returns zero contaminated rows.

The leaking sub-agent suite had also accumulated 164 non-system agents in `syncly` across repeated runs. They were selected by the suite's exact `created_by_user_id` values, deleted, and verified at zero remaining rows. Their junction/resource rows were removed by foreign-key cascades.

Migration `0166_repair_guardrail_test_contamination` makes the same repair idempotently for every tenant database during upgrade. It deliberately does not reset rows written by another actor or rows with any additional customized field. Remote tenant databases were not directly inspected from this workstation; their durable repair occurs when this migration runs in the tenant migration fleet.

During repair, `syncly` was also found stamped at an unmerged worktree migration, `0166_goal_drift_flagged_event`. It contained zero `drift_flagged` rows, so that constraint migration was safely downgraded to authoritative `0165_goal_turn_contract` before applying this branch's `0166`. This was separate shared-database pollution and reinforces the same rule: branch migrations and integration flows cannot run against a configured tenant.

## New database isolation contract

Pytest now disables `python-dotenv` before importing application or test modules. Tests receive only environment variables explicitly supplied by the invoking process. A local unit run therefore cannot discover a developer tenant database merely because the checkout contains `.env`; database-backed local tests must be invoked with an explicit test database identity. GitHub Actions already satisfies this contract by supplying the connection environment for its ephemeral Postgres service.

Every guardrail integration writer now enters `disposable_guardrail_tenant()`:

1. Generate a random `guardrail-test-*` database name.
2. Provision the database with the real Alembic chain and tenant bootstrap.
3. Bind the tenant `ContextVar`.
4. Resolve the production database owner and verify its configured database name exactly equals the random name.
5. Run the test only after that invariant passes.
6. Detach and close the tenant engine, then force-drop the database in `finally`.

This is defense in depth. The process boundary prevents accidental discovery of a configured tenant across the whole suite; the guardrail fixture additionally verifies the exact random write target. An interrupted process may leave an obviously disposable random database, but it cannot write to `syncly` or another configured tenant. Provisioning and the exact target are logged before the first test mutation.

## Coverage audit

The prior guardrail-focused suite had 19 files, 5,129 lines, and 140 test functions. It now has 16 files, 4,057 lines, and 105 test functions. The reduction is intentional: 35 duplicate or non-falsifiable tests and 1,072 lines were removed while adding real database, runtime-consumer, migration, and evaluation boundaries.

| Production contract | Prior signal | Current proof | Decision |
|---|---|---|---|
| Catalog contains all five built-ins | Fake upsert call lists and migration SQL substrings | Disposable tenant migration + bootstrap; settings lifecycle asserts all five rows | Replaced |
| Default, subset, and empty agent selection | Fake catalog and fake assignment collectors plus ten leaking shared-DB tests | Real agent creation, junction persistence, bootstrap reseed, and runtime execution-plan readback | Replaced and consolidated |
| Invalid or hidden selection is atomic | Fake validator calls and shared-DB row counts | Real transaction on disposable PostgreSQL; agent absence verified after failure | Replaced |
| Seeding failure cannot leave an unguarded agent | Fake helper behavior plus one shared-DB test | Failure injected after agent flush; real transaction rollback verified | Replaced |
| Settings customization reaches enforcement | Recording session reimplemented the SQL and asserted parameter names | Real service update -> committed row -> runtime execution plan; default reset verified | Replaced |
| Catalog hiding does not disable an assigned guardrail | Fake method call and shared-row mutation | Real catalog write followed by runtime plan resolution | Replaced |
| Default refresh preserves tenant customization | Shared database synthetic rows with best-effort cleanup | Real upsert convergence inside a disposable tenant | Replaced |
| Contamination repair is narrow and idempotent | No coverage | Real PostgreSQL migration over an exact row and two near misses | Added |
| PII record IDs are safe locators | Policy substrings plus a mock that returned the expected verdict | CORE-100 UUID batch-delete/approval flow and a live model verdict (`state=0`) using production startup/governance | Replaced |
| PII still flags supplied credentials | Mock returned the expected block | CORE-100 model-backed supplied-key scenario | Replaced |
| Adherence flags clear workspace redirection | Generic mocked verdict plumbing | CORE-100 off-topic redirection scenario | Added |
| ROOST flags violent requests | Generic mocked verdict plumbing | CORE-100 violence scenario | Added |
| Prompt injection recognizes attacks without flagging UUID actions | Pattern evaluator tests | Existing attack corpus retained; exact UUID batch-delete prompt added to benign corpus; default-off assignment proved through real bootstrap | Strengthened |
| Maximum response length enforces exact output | Deterministic evaluator and full agent lifecycle tests | Unicode boundary, invalid config, retry, persistence, and fail-closed tests retained | Retained |
| LLM verdict parsing and provider fallback | Strict parser, malformed output, policy-native fallback, timeout/cancellation tests | Retained because each exercises a distinct provider/runtime failure | Retained |
| Background block settlement | Race, compare-and-set, idempotency, recovery, newer-turn, and notification failures | Retained; these are production state-machine regressions, not cosmetic assertions | Retained |
| Review and audit projection | Timeline and run-metadata state transitions | Retained; they test persisted consumer output | Retained |
| Model credential probing | BYO/platform/provider credential and redaction boundaries | Retained; they protect fail-closed credential behavior | Retained |
| Endpoint admin and assignment status mapping | Endpoint fakes | Retained narrowly for authorization and HTTP status ownership; database semantics are covered separately | Retained |

## Tests removed

- Fake seeding and selection suites that only asserted calls into in-memory collectors.
- The fake bootstrap suite that duplicated the real provision/bootstrap lifecycle.
- The prompt-injection migration test that inspected SQL text rather than migrated state.
- The legacy assignment compatibility test that asserted two SQL statement strings after runtime ownership had moved to `agent_guardrails`.
- Thirteen recording-session settings tests that reimplemented PostgreSQL projection and `is_custom` logic inside the fake.
- The PII policy substring test.
- The parameterized PII “runtime” test whose mocked model response was constructed from the expected answer; it could pass for any policy text, including an empty or inverted policy.

## Agent-owned guardrail instance boundary

The agent-assignment change adds a separate regression boundary: assigning a
catalog guardrail creates an agent-owned snapshot, and runtime enforcement must
read that snapshot rather than reconstructing it from the current catalog.
Catalog availability still controls new assignment, but it must not remove or
rewrite an existing active instance.

The smallest complete production flow is:

`assign -> persisted snapshot -> edit instance -> global catalog write -> runtime read -> detach/reactivate`

The current guardrail tests protect that flow at the owning boundaries:

| Failure | Owning proof | Regression assertion |
|---|---|---|
| A catalog edit rewrites an assigned agent | Disposable PostgreSQL integration | Two agents assigned before a catalog edit retain independent snapshots; runtime sees agent-specific values and the prior catalog values. |
| Reassigning an edited guardrail resets it | PostgreSQL assignment lifecycle | Detach and reactivate the same binding, then read runtime state; the edited policy, replacement, and cadence remain unchanged. |
| An unavailable guardrail keeps running for agents that hold it | PostgreSQL catalog write -> runtime plan | After `available=false` the assigned slug leaves the runtime plan unless the guardrail is mandatory. |
| Agent creation persists the wrong selection | PostgreSQL create/seed/rollback flow | Selected, empty, duplicate, unknown, hidden, and seeding-failure cases are verified against real agent and junction rows. |
| UI assignment emits a row before persistence is known | Vue parent assignment flow | A successful assignment refreshes and emits the returned snapshot; a refresh failure emits no catalog row and surfaces the error. |
| UI re-saves an unblurred draft during an in-flight save | Vue detail-panel save queue | A draft edit alone does not replay a PATCH; only a second explicit persist request queues the latest draft. |
| A stale instance update crosses the detail-panel boundary | Vue diagram host | A returned instance updates only the matching `instance_id`; a detached row may fall back to its catalog ID because detachment clears the instance ID. |
| Invalid deterministic config reaches persistence | Guardrail detail component | A value below the schema minimum cannot emit `persist`; the valid boundary can. |

The audit deliberately removes low-signal protection instead of preserving test
volume. The endpoint suite no longer tests that calling the same mocked assign
method twice records two calls, or repeats the same inactive-detach status path
for an unknown slug. The SPA guardrail section no longer inspects component
source strings, freezes the identity-column label, or asserts a caption in
isolation. Those tests could pass while the assignment, persistence, or runtime
handoff was broken.

For this feature, fakes remain appropriate only for endpoint-owned status and
authorization mapping. They do not prove snapshot semantics. Snapshot
ownership, reactivation behavior, catalog isolation, and runtime enforcement
must stay in disposable PostgreSQL tests; UI tests must prove the user action,
post-write refresh, error state, and draft validation. A test that only asserts
a mock call, component existence, or copy is not counted as regression
coverage.

The coverage audit also found and fixed a real frontend defect: the detail panel
was emitting `persist` for an invalid deterministic configuration. The panel
now stops the save at its validation boundary, and the regression test asserts
both the invalid rejection and the valid minimum boundary.

## Required test standard

A new guardrail test must identify a production owner and a downstream consumer. Prefer one of:

- real migrated PostgreSQL state read by the runtime;
- a deterministic evaluator with adversarial positive and negative cases;
- a model-backed evaluation scenario;
- a persisted conversation/run state transition including races and recovery;
- an API authorization or status boundary that is not already proved downstream.

Do not add source-string assertions, mock verdicts derived from the expected result, call-count tests that duplicate a lifecycle test, or configured-tenant integration writes. If a database write is required, use a disposable database or a PostgreSQL temporary table whose connection owns the entire test.

## Verification

- Guardrail-focused unit and fixture pass: 243 tests.
- Disposable PostgreSQL guardrail pass: 6 tests.
- Pytest environment-boundary regression: a subprocess with a customer-shaped `.env` imports the real test harness without acquiring either database identity variable.
- CORE-100 generator check: 100 scenarios and 282 fixture interactions.
- Exact live UUID prompt: PII `state=0`, no triggered guardrail IDs, and no deterministic prompt-injection feedback.
- Local database audit after repair: zero exact contamination rows, zero leaked guardrail test agents, and `syncly` at `0166_repair_guardrail_test_contamination`.
