> **Historical report — September 26, 2026.** The measurements, findings and procedures below describe the original branch and its then-current main, not a qualification of the current release. In particular, historical process-kill, lease-edit and externally configured stack commands are not supported current instructions.
>
> The current disposable entrypoint is `scripts/run_budget_lab.sh accounting`. It uses a newly owned internal Docker network and generated tenants. Only explicitly selected scenarios run; a short accounting qualification does not repeat the historical load/crash campaigns. Current accounting and auth protocols take precedence over historical expectations. Source restoration itself is not a PASS result.

## Current disposable source capability (unqualified until a retained run says otherwise)

Use `scripts/run_budget_lab.sh accounting smoke` for one direct native HTTP → controlled provider → actual worker delivery → ledger/counter/report check. Other explicit scenarios are `matrix`, `ledger`, `load`, `kill`, `rpm`, `user-cap-eval`, `funder-lost`, and `withdrawn`. They do not run automatically. The crash scenario reads its actual owned job lease after killing that worker and allows its remaining duration plus the existing 180-second startup and 240-second delivery/recovery allowances (up to roughly 22 minutes for a full 900-second lease); it never edits leases. The lost-funder scenario deletes only its generated pool's validated key on this run's fresh Redis instance. Zero-dispatch/zero-charge assertions apply when unavailable admission is observed; if canonical recovery wins the race, the receipt records the actual generation/rebuild evidence and reports UNVERIFIED (exit 2), never a false product failure or PASS. A new dispatch using the deleted generation remains a violation. The withdrawn scenario retains prior signed funding identity and proves that a newly exchanged default context cannot silently reset the original QA pool.

The original `fresh-unestimated` target now has reviewed pricing. That scenario exits with an explicit unavailable error before requests under today's catalog; it is never reported as PASS, replaced by a made-up model, or used to justify the rejected observe-mode bypass. Current ES-473 refusal remains covered at its existing admission owner. This is a changed historical precondition, not execution proof of an unestimated request today.

Every accounting invocation creates a fresh internal Docker project and generated tenant databases. No service publishes a host port. Its only HTTP traffic is container loopback; PostgreSQL and Redis use that owned internal network. Two separate web/worker compositions keep the real core-default and QA-extension primary funders distinct. The BYO tenant saves a synthetic key through the real API. A project-scoped evidence archive, logs, exact owned resource IDs and cleanup result remain under `.local/budget-accounting/<run-id>/` after cleanup. No host credentials, auth files, or arbitrary restart commands are accepted.

---

## Original September 26 report (historical)


# Budget accounting under load and across tenant types

**Date:** 2026-09-26. **Bases verified:** `codex/evals-runtime-policy` at `1f1ce5fd0` (this branch) and a local,
unpushed merge of `origin/main` (`114e333fa`) with that branch (`2bda31e9e`, conflict resolution in section 7).
**Stack:** real API (`WORKER_MODE=web`) and worker (`WORKER_MODE=worker`) processes per deployment, a dedicated
PostgreSQL 16 container (`max_connections=400`), a dedicated Redis 7 (`noeviction`), and the controlled provider
`tests/fixtures/budget_load/fake_llm_provider.py`. No paid provider was called.

## 1. The money path

One provider call, in order. Line numbers are on `1f1ce5fd0` plus this branch.

| # | Stage | Owner (file: function) | What is written |
|---|---|---|---|
| 1 | Budget context | Auth0/M2M/auth-service/dev principals: `app/middleware/auth0_middleware.py` builds `tenant_budget_context(tenant)` (core `default` provider, tenant subject). Runtime sessions: `app/endpoints/runtime_auth.py:_resolve_runtime_context` → `framework/extensions/budget_context.py:resolve_budget_context` (extension `BudgetPrimaryContextProvider`, else `framework/budget/providers.py:tenant_budget_context`), sealed in the runtime snapshot. Eval jobs keep the creator's context in `batch_jobs.metadata.budget_context` (`app/endpoints/evals.py:process_evaluation_run_job`). | nothing |
| 2 | Guardrail identity | `framework/extensions/budget_context.py:attach_budget_guardrail_identity` (extension `BudgetGuardrailIdentityContributor`, else core user id) | nothing |
| 3 | RPM limiter | `framework/llm/litellm_service.py:check_and_reserve_tenant_capacity` → `_check_llm_rate_limit_for_user` (4036). Redis `rate_limit:llm:{tenant\|user}:{tenant}[:{user}]:{minute}`, INCR, TTL 65 s, decremented on rejection. Limits are process settings `LLM_RATE_LIMIT_RPM_PER_TENANT/USER`. | Redis counter only |
| 4 | Charge plan | `litellm_service.py:capture_provider_charge_plan` (1926): code catalog rate card (standard list / platform scope-bound), control-DB card, or local-development card | nothing |
| 5 | Prepare attempt | `litellm_service.py:arm_provider_dispatch_accounting` (4345): `funder_runtime.load_runtime_fence` (93) reads `funder_authorities` for the context's subject and month; `request_price_ceiling.price_request_reservation` → `estimate_chat_reservation` (64): LiteLLM `token_counter(messages, tools)` × input price + `max_tokens` × output price; `provider_dispatch_attempt.arm_provider_dispatch_attempt` → `attempt_evidence.prepare_attempt_in_session` (32) | `provider_attempt_evidence` (`pre_dispatch`, `budget_provider`, `budget_subject_key`, `reserved_ceiling_usd`, price snapshot, funding snapshot) |
| 6 | Admission | `framework/budget/funder_admission.py:admit_prepared_attempt` (166) → `_admit_prepared_attempt` (206): re-derives the estimate digest; `user_admission.user_cap_in_session`; `funder_delivery.enroll_funder_attempt_in_session` (63); then **Redis, no SQL session held**: `user_redis.UserRedisCounter.reserve` (human principals, even when the cap is disabled) and `funder_authority.FunderRedisAuthority.reserve`; then a second transaction re-checks enrollment and user cap and CASes `pre_dispatch → dispatchable`. Denial → `ReservationDenied` → `BudgetLimitReached`; unavailable/lost reply → `_reject_before_dispatch` (121) → `BudgetEnforcementUnavailable`. | `funder_attempt_bindings`; Redis funder hash `reserved += ceiling, active += 1`; Redis attempt receipt; user `reserved += ceiling`; evidence `dispatchable` or `rejected` |
| 7 | Dispatch | `litellm.acompletion` / `litellm.aresponses`; OpenAI and OpenRouter calls carry `X-Client-Request-Id` / `user` = `provider_request_id` | provider request |
| 8a | Settle (measured) | success: rate card × provider usage → `ExecutionCharge`; `record_llm_usage_event` (4082) → `_enqueue_llm_usage_event_payload` (4615) → `provider_dispatch_attempt.prepare_provider_dispatch_finalization_in_session` → `transition_attempt_in_session` (101) → `funder_delivery.append_funder_outcome_in_session` (149); outbox `record_llm_usage` → `outbox_handlers._record_llm_usage` → `llm_usage_events` | one transaction: evidence `settled`, `funder_delivery_events(settle, budget_charge_usd)`, outbox row; then `llm_usage_events` (`charge_source`, `pricing_basis`, `budget_provider/subject/period`, `provider_attempt_id`, unique `usage_event_key`) |
| 8b | Uncertain | dispatched failure that is not `AuthenticationError` (`_record_failed_provider_attempt` 2646, `_PROVEN_NO_SPEND_PROVIDER_REJECTIONS` 2619), crash, timeout: `record_provider_dispatch_unknown`; stale `dispatchable` > 300 s → `funder_delivery.recover_funder_reservations` (430) | evidence `unknown`; **hold retained**; no usage row |
| 9 | Deliver | worker lane `framework/workers/funder_recovery_worker.py:_deliver` → `funder_delivery.deliver_funder_events` (280), scheduled `* * * * *` | Redis funder `settled += charge, reserved -= ceiling, active -= 1`; attempt receipt `settled`/`released`; user counter outcome; `delivered_generation` |
| 10 | Enroll / reconcile | `_reconcile` → `funder_enrollment.reconcile_missing_tenant_budget` (enrolls the composition's unscoped primary context from saved policy), `user_reconciliation.reconcile_users`, `funder_rollover`, `funder_reconciliation.reconcile_due_funders` (hourly audit; rebuild on drift or lost Redis state) | `funder_authorities`, Redis state, user projection |
| 11 | Reports | admin `GET /api/v1/admin/budget` (live Redis state) and `/usage` (`billing/scoped_usage_summary.load_scoped_usage_summary`, rollups from `llm_usage_events`); eval report `framework/services/evaluation_run_service.py` sums `execution_metrics.total_cost` (agent-side metrics, Float) | nothing |

**Redis keys (all persistent, no TTL; a missing or expiring key is "unavailable", never zero):**
`agentflow:funder:v1:{sha256(env:tenant_shard:subject_key:period)}:state` (`schema, generation, policy, cap,
settled, reserved, active`, integers in 1e-8 USD), `…:generation:{gen}:attempt:{attempt_id}` (`evidence, ceiling,
phase, outcome, charge`), `…:generation:{gen}:correction:{event_id}`, `…:recovery`;
`agentflow:users:v1:{sha256([env, shard, period])}:state|users|attempts|recovery`.
**Fencing:** every Lua call carries `generation`, policy digest and cap; a mismatch is `fence_mismatch`
(unavailable). Attempt receipts are keyed by generation and evidence digest, so a replayed settle is `existing`,
a divergent one is `conflict`. Rebuilds publish a new generation and a `replay_cutoff`; older delivery events are
folded, not re-applied.

**Extension seams:** `BudgetPrimaryContextProvider`, `BudgetGuardrailIdentityContributor`,
`BudgetReportingEntitlementProvider`, `BudgetReportingSubjectLabelProvider`, policy template defaults, scoped
funding resolvers (`framework/extensions/budget_context.py`). **Syncly's extension (`11b50d18`) registers none of
them**: Syncly tenants are funded by core's `default` tenant subject. Xplor registers a primary context
(`xplor` tenant or HQ-pool subjects, templates `xplor-unscoped-tenant` / `xplor-independent-account`), no
guardrails, and reporting providers. The lab's non-Syncly tenant uses
`tests/fixtures/budget_load/qa_funder_extension.py`, modelled on Xplor's unscoped path.

**Retired, still present:** the fixed-amount monthly Redis reservation (`litellm_service.py:_reserve_budget_amount`
2289, `_reserve_tenant_and_user_budget` 3001) has no caller; `prepare_provider_budget_attempt_with_reservation` and
`_prepare_provider_budget_attempt` return `None`; `framework/budget/enforcement.py`/`attempts.py`
(`ProviderAttemptBudgetManager`) are exercised only by `make test-budget-lab`
(`tests/performance/test_budget_local_scale.py`), which therefore load-tests an engine that no request uses.

## 2. Tenant-type matrix

Each tenant ran the same evaluation (2 questions: calculator tool call + plain answer; candidates
`openai/gpt-5.4-mini` over the Responses API and `anthropic/claude-haiku-4-5-20251001` over Messages; judge
`gpt-5.4-mini`), through the real API and worker. Identical results on both bases.

| Tenant | Mode / auth | Funder (`budget_provider`) | Provider requests (credential) | Settled | Funder settled Δ | User Δ | Holds after | Report `total_cost` |
|---|---|---|---|---|---|---|---|---|
| a `syncly` | platform, dev principal, Syncly extension loaded | `default` tenant | 10 (platform keys) | 10 × rate card = $0.01362 | +$0.01362 | +$0.01362 | 0 | 0.01362 available |
| b `byo` | BYO keys (`standard_list`), dev principal | `default` tenant | 10 (tenant BYO keys only) | $0.01362 | +$0.01362 | +$0.01362 | 0 | 0.01362 available |
| c `qa` | platform, runtime session, qa-funder extension | `qa-funder` tenant | 10 (deployment-2 keys) | $0.01362 | +$0.01362 | n/a (no guardrails) | 0 | 0.01362 available |

Checked per attempt: evidence `budget_provider`/`budget_subject_key` equal the funder; the Redis attempt receipt
ceiling equals the evidence ceiling and is `settled`; tokens equal the provider's returned usage; charge equals
usage × catalog price exactly; headroom (`cap − settled − reserved`) fell by exactly the charge; report equals the
usage sum (to the cent; the report value is a float, section 5 F5). BYO calls reserve and settle against the same
funder and user counter as platform calls (intended, per Justin).

**Funder removed (c):** with the qa funder's Redis state deleted, a 2×2 run dispatched **0** provider requests,
all 4 attempts `rejected` in evidence, 0 usage rows, category `budget_unavailable`. The worker rebuilt the state
from durable evidence about one minute after its lease expired (settled restored exactly). The eval layer reports
these provably-unspent attempts as `unknown` and cost `incomplete` (F2).
**Extension stops contributing its funder:** restarting deployment 2 with
`qa_funder_withdrawn_extension.py` made the worker enroll a *new* core `default` funder ($100 migration-seeded
policy, $0 settled) next to the qa funder ($0.31 cap, $0.04168 settled); the next call settled against `default`
(F6).

## 3. Load

Configuration (both bases): `EVALUATION_CANDIDATE_CONCURRENCY_LIMIT=4` (default), default DB pools
(5 + 10 overflow), `LLM_CONCURRENCY_LIMIT` default 30, enforcement on. Concurrently:
3 eval runs (a: 4 questions × 2 models; b: same plus a `[hang]` question; c: same) with judges;
40 direct `POST /api/v1/llm/chat` calls on tenant a by one user (`gpt-5.4-mini`, `max_tokens=2000`, 8 s provider
delay, half streamed) with a user cap of `25.5 × ceiling` = $0.22969; 15 direct calls on tenant c with the qa funder
cap lowered through `PUT /api/v1/admin/budget` to settled + $0.30 (stored as $0.31, F8); 3 direct calls the provider
never answers. A watcher read every funder and user counter every 20 ms.

| Measure | branch | main-merge |
|---|---|---|
| Wall clock (all calls terminal incl. 300 s hangs) | 301.5 s | 302.0 s |
| Provider requests (by credential) | 86 (d1 platform 42+6, BYO 15+7, d2 15+1) | 86 (same) |
| Watcher samples; any exposure > cap | 12,344; none | 12,793; none |
| Peak exposure (cap) | user 0.22532 (0.22969); qa 0.24321 (0.31) | same ±0.0001 |
| Direct tenant-a calls | 25 admitted, 5 denied `429 budget_limit_reached`, 10 `503 Server at streaming capacity` (before admission) | same |
| Denied calls reaching provider | 0 (request ids) | 0 |
| Settled = usage × rate card | 100 % of rows, exact | same |
| Hanging calls | 3 direct `unknown` after 300 s timeout, 2 eval `unknown/provider_timeout`; holds retained | same |
| Eval runs | a completed 8/8; b 8/8 + 2 unknown, cost `incomplete`; c 8 × `failed/tenant_budget` (funder cap), cost $0.0016 available | same |
| Ledger after | Redis settled == Σ usage; reserved == Σ ceilings of `unknown` attempts; 0 duplicate `usage_event_key`, 0 double settles | same |
| Peak PostgreSQL connections (dedicated server, all 4 processes + lab) | — | 49 |

**Worker `kill -9`** with 4 candidate calls in flight: run completed, 4 attempts `unknown/unknown_outcome`, judges
`not_run`, each question dispatched exactly once per model (no re-dispatch), report `incomplete`, the 4 attempts'
evidence went `dispatchable → unknown` with their holds retained, and ledger equality held. The 900 s claim lease was
expired by SQL to compress time (not a product path). Identical on both bases.

**RPM limiter** (`LLM_RATE_LIMIT_RPM_PER_TENANT=6` on deployment 2 only): 20 + 20 simultaneous calls; tenant c got
exactly 6 provider requests (limiter counter 6), 14–16 `429 llm_rate_limit_exceeded` with no attempt row;
tenant a 20/20 with no counter key. Rate-limited eval attempts are `failed/agent_rate_limit`, cost available.
The limit is a process setting keyed per tenant in Redis; there is no per-tenant configuration.

**Fresh tenant, unestimated model (#1580 class), enforcement on:** branch — first Gemini chat `503 not enrolled`;
after worker enrollment `503 no supported admission estimate`; authority stayed `active`; other tenants and
estimated chats flowed. main-merge — first-use opened the pool on the first chat but every human chat failed
`user_projection_missing` until the worker lane published the user projection (F7); afterwards Gemini estimates
were admitted, and the controlled provider's 404 left those attempts `unknown` with holds (O2).

## 4. Invariants the lab enforces

`tests/performance/budget_load/lab.py` and `load.py` (operator-run; not collected by pytest) fail the run on any of:
exposure above a cap at any sample; a denied call reaching the provider; provider request count ≠ dispatched
attempts per credential; a settled charge ≠ provider usage × rate card; Redis `settled` ≠ Σ usage for the funder;
Redis `reserved`/`active` ≠ ceilings/count of `dispatchable`+`unknown` attempts; duplicate `usage_event_key` or
double settle; eval report ≠ usage sum; admin `/usage` rollups ≠ ledger or `committed/unsettled` ≠ Redis;
re-dispatch after a crash; RPM bound or cross-tenant leakage.

## 5. Findings

| ID | Finding | Where | Reproduction | Status |
|---|---|---|---|---|
| F1 | An extension's registered policy template is never provisioned, so an extension-funded tenant cannot enroll: the worker raises `BudgetPolicyNotProvisionedError` every minute and every dispatch fails `budget_unavailable` until a tenant admin **saves** budget settings. On main, first-use fails the same way and admin `GET` also 503s. Affects Xplor (`xplor-unscoped-tenant`, `xplor-independent-account`). | `framework/budget/funder_enrollment.py:reconcile_missing_tenant_budget`; `deployment_activation.py:181`; main `funder_first_use.py:_create_empty_pool` | `tests/integration/test_funder_initial_reconciliation.py::test_enrollment_provisions_the_extension_registered_policy_template` (fails on baseline) | **Fixed here** (enrollment provisions the registered default, as the admin endpoints do). main's first-use needs the same when this merges. |
| F2 | Pre-dispatch `budget_unavailable` (evidence `rejected`, zero dispatch) is reported as `unknown` and cost `incomplete/uncertain`, although nothing could have been charged. `budget_limit` for the same situation is `failed`. | `app/endpoints/evals.py:141-156` (`_evaluation_failure_status`), `126` | lab `funder-lost qa` (fails on both bases) | Handoff (evals owner): add `budget_unavailable` to `_KNOWN_NO_GENERATION_ERROR_CATEGORIES`; every `BudgetEnforcementUnavailable` is raised before dispatch (`litellm_service.py:4361,4409,4521,4570,4593`). |
| F3 | A user-cap denial is reported as the tenant budget: `ReservationDenied('user_capacity')` becomes `BudgetLimitReached` → `tenant_budget`, message "monthly AI budget has been reached". | `framework/llm/litellm_service.py:4579-4587`; classifier `agent_chat_error_classifier.py:262` | lab `user-cap-eval syncly` (fails on both bases) | Handoff (litellm_service owner): raise `UserBudgetExceeded` for `user_capacity`. |
| F4 | Evals: an attempt that settled a paid call and was then denied on its next call is `failed/tenant_budget` while its cost is non-zero ("failed" ≠ "provably no charge"). The money is correct: the report shows the known cost as available. | `app/endpoints/evals.py:126-138` | load run c: 8 failed, report $0.0016 | Handoff: decide whether `failed` may carry known spend. |
| F5 | Eval report cost is summed from `execution_metrics.total_cost` (Float, agent-side), not from `llm_usage_events` (Decimal ledger): 0.013620000000000004 vs 0.01362. Equal to the cent in every run here; a second source of truth. | `framework/services/evaluation_run_service.py:1810,1922`; `migration_models.py:1248` | matrix | Handoff (evals). |
| F6 | When an extension stops registering its primary context, core silently falls back to the `default` tenant subject and the worker enrolls a fresh $100 pool with $0 settled: caps reset and spend splits across funders. | `framework/extensions/budget_context.py:365-366` + `funder_enrollment.py` | restart deployment 2 with `qa_funder_withdrawn_extension` | Reported (design decision). |
| F7 | main only: first-use opens an unused pool on the first chat, but human chats still fail `user_projection_missing` until the worker lane publishes the tenant-month user projection (new tenant: until the worker discovers it). | main `funder_first_use.py`, `user_redis.py` `_OPERATE` | lab `fresh-unestimated` on main | Reported for the #1531 owner. |
| F8 | Admin cap input is silently rounded to cents (0.31362 → 0.31) instead of being rejected. | `app/endpoints/budget.py:419` | load setup | Reported. |
| F9 | `make test-budget-lab` load-tests the retired `ProviderAttemptBudgetManager`, and `scripts/run_budget_lab.sh` lists a missing file (`tests/integration/test_budget_schema_activation_postgres.py`). The fixed-amount monthly reservation chain in `litellm_service.py` (2289, 3001) is dead. | as listed | `ls`, `grep` | Reported (delete-over-add candidate; `litellm_service.py` owned by another agent). |

Observations (by design, but costly): **O1** holds are released only by the worker's one-minute delivery lane, so
a settled call keeps its full ceiling reserved until delivery (load peak exposure $1.49 vs $0.07 actually settled on
tenant a); a worker outage turns every settled call into a stale hold until caps deny. **O2** any dispatched
provider error except `AuthenticationError` — including 4xx/404 and 5xx — is `unknown` and keeps its hold for the
month. **O3** 10 of 40 streamed direct calls were refused `503 Server at streaming capacity` before admission.
**O4** a rate-limited streamed chat-completion writes a $0, unattributed failed usage row; the Responses path writes
none.

## 6. Coverage (provider × pricing × tenant × stream × outcome)

Exercised: OpenAI Responses (stream) and chat completions (stream and non-stream), Anthropic Messages (stream);
rate-card pricing (code catalog standard list); platform and BYO keys; core and extension funders; success, tool
call, provider timeout (hang), provider 404, pre-dispatch denial (user and funder), pre-dispatch unavailable (no
authority, lost Redis state, unestimated model), RPM denial, worker crash. **Not exercised here:** OpenRouter
`provider_receipt` settlement and Gemini wire format (owned by the receipt agent; needs recorded real responses),
Bedrock and control-DB rate cards, scoped (HQ-pool) extension funders, cancellation by the user, provider 5xx after
partial stream, and Anthropic non-stream.

## 7. Main-merge notes

`git merge origin/codex/evals-runtime-policy` into `origin/main` conflicts in `framework/billing/request_price_ceiling.py`
(main removed the provider allowlist, #1580), `framework/llm/litellm_service.py` (three hunks: main requires a charge
plan and drops the local-development fallbacks, #1577), `framework/agents/agent.py` (comment) and
`prompts/dynamic/available_wiki/PROMPT.py` (fixture-set rename vs scope partition). The lab resolution took main's side
for both budget files and combined the prompt key; Alembic needed a no-op merge of heads
`0244_maintenance_claim_scope_partition` and `0256_backfill_evaluation_candidate_answers`. This is local-only
evidence, not a proposed resolution.

## 8. Running the lab

```bash
# 1. dedicated services
docker run -d --name evals-budgetload-pg -p 127.0.0.1:15499:5432 -e POSTGRES_PASSWORD=postgres pgvector/pgvector:pg16 -c max_connections=400
docker run -d --name evals-budgetload-redis -p 127.0.0.1:16611:6379 redis:7
FAKE_LLM_LOG=/tmp/fake.jsonl uv run uvicorn tests.fixtures.budget_load.fake_llm_provider:app --port 18621
# 2. per deployment (tenant DBs migrated with scripts/db_migrate.py), common env:
#    ENVIRONMENT=development LOCAL_DEVELOPMENT=true DEV_AUTH_BYPASS=true AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=true
#    REDIS_URL=redis://127.0.0.1:16611/0 OPENAI_BASE_URL=http://127.0.0.1:18621/v1 ANTHROPIC_API_BASE=http://127.0.0.1:18621
#    ENCRYPTION_KEY=<64 hex> TENANT_NAMES=<tenant dbs> and fake OPENAI_API_KEY/ANTHROPIC_API_KEY per deployment
#    deployment 2 adds AGENTFLOW_EXTENSION_MODULES=tests.fixtures.budget_load.qa_funder_extension
#    AGENTFLOW_RUNTIME_AUTH_PROVIDER=qa-funder AGENTFLOW_RUNTIME_SESSION_SCOPES="agentflow:conversations agentflow:agent:chat agentflow:admin"
#    run WORKER_MODE=web and WORKER_MODE=worker processes for each
# 3. scenarios (lab.json names each tenant's db, base_url, auth, budget_provider, credentials, user_caps)
uv run python -m tests.performance.budget_load.lab --config lab.json matrix
uv run python -m tests.performance.budget_load.lab --config lab.json load 40 25
LAB_WORKER_RESTART="<start worker cmd>" LAB_WORKER_PORT=<port> uv run python -m tests.performance.budget_load.lab --config lab.json kill syncly
uv run python -m tests.performance.budget_load.lab --config lab.json rpm qa syncly 6      # deployment 2 with LLM_RATE_LIMIT_RPM_PER_TENANT=6
uv run python -m tests.performance.budget_load.lab --config lab.json funder-lost qa
uv run python -m tests.performance.budget_load.lab --config lab.json user-cap-eval syncly
uv run python -m tests.performance.budget_load.lab --config lab.json fresh-unestimated fresh syncly gemini/gemini-3.5-flash
uv run python -m tests.performance.budget_load.lab --config lab.json ledger
```
