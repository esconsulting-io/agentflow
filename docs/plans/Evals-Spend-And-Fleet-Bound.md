# Evals Gate 5: spend policy and worker-fleet bound

**Date:** 2026-09-26. **Base:** core snapshot `1f1ce5fd0` (`codex/evals-runtime-policy-snapshot-20260926`).
**Scope:** the Gate 5 item of [Evals-Next-Work-Plan.md](Evals-Next-Work-Plan.md). Deployment facts come from a
read-only clone of `SynclyUS/infrastructure` at `b07dfb8` plus the `AGENTFLOW_SERVICE_ENVIRONMENT_JSON` GitHub
environment variables for `dev-next` and `prod-next`. Nothing in the infrastructure repository was changed.

## 1. What is enforced today

### Per provider call

Every chat provider call made by a candidate or judge turn goes through `framework/llm/litellm_service.py`
(`arm_provider_dispatch_accounting`) and then `framework/budget/funder_admission.py`:

1. A durable `provider_attempt_evidence` row is written in `pre_dispatch` with the funding snapshot (tenant, user,
   budget context) and a price snapshot from the code model catalog or the tenant's charge plan.
2. The call is priced by `estimate_chat_reservation` (`framework/billing/request_price_ceiling.py`):
   `input_tokens × input price + max output tokens × output price`, where `input_tokens` is LiteLLM's count of the
   assembled request. The module states this is an estimate, not a certified worst case: actual settlement can
   exceed it and is always recorded in full.
3. `_admit_prepared_attempt` checks the **user cap** (policy `user_budget_enabled`, a `user_budget_config` override,
   otherwise `user_monthly_cap_usd`) and then reserves the estimate atomically in Redis against both the **user
   counter** and the **funder** (the tenant or the shared/pooled subject in `BudgetContext.funder_subject`). Both
   are Lua compare-and-reserve operations: `settled + reserved + amount > cap` denies. Real PostgreSQL/Redis tests
   (`tests/integration/test_funder_admission.py`, `test_user_redis_admission.py`) prove that concurrent calls cannot
   over-reserve either cap and that a lost reserve reply is never treated as permission.
4. Only after reservation and a durable `pre_dispatch → dispatchable` compare-and-swap does the provider see the
   request. Settlement replaces the hold with the actual charge; a denial (`ReservationDenied`) becomes
   `BudgetLimitReached`, and an unavailable authority becomes `BudgetEnforcementUnavailable`. Neither is dispatched.

### Optional per-run cap (added after this memo; decision B below)

`POST /evals/runs` accepts an optional `max_cost_usd` (an exact decimal string, at most eight fractional digits,
`> 0`), stored on `evaluation_runs.max_cost_usd`. Without it, every turn draws on the caller's monthly user cap and
the funder's monthly cap until they deny, exactly as before. With it:

- The eval worker binds `RunBudget(run_id, cap_usd)` to the job's principal (`runtime_run_budget`), read from the
  run row for every job, so the original job, a recovered job and all three rerun routes use the same cap.
  `arm_provider_dispatch_accounting` captures it in the attempt's funding evidence (`funding.run_budget`).
- `_admit_prepared_attempt` reserves the call's estimate against a tenant-wide run projection
  (`framework/budget/run_budget.py`) before the user and funder counters, using the user counter's Lua engine. A
  call that does not fit is refused before dispatch with `RunReservationDenied("run_capacity")`, surfaced as
  `RunBudgetReached`, category `run_budget`, attempt `failed` (known no charge). The monthly caps keep
  `BudgetLimitReached`, so whichever cap is tighter denies, with a distinct error.
- Holds, settlement and release use the existing delivery lane: the run counter is settled with the same exact
  `budget_charge_usd` as the user and funder counters, an uncertain call keeps its hold, and a release is applied
  once per delivery sequence. The projection is rebuilt by the funder recovery worker (`reconcile_runs`) from the
  same bindings and delivery events; there is no run spend ledger. It is not per month, so a run that crosses a
  month boundary keeps one counter.
- Admission checks the pre-dispatch estimate, which is not a certified bound (see the pricing audit, B2). The exact
  charge is always recorded in full, can exceed the estimate, and then denies every further call of the run.

### How judge calls are funded

The judge is an ordinary agent turn (`_chat_with_agent_impl`) run with the **run owner's principal and the budget
context captured on the batch job** (`batch_jobs.metadata.budget_context`). It uses the same user counter and funder as
the candidates. The judge model is the requested judge model, else the tenant model waterfall's strict-JSON-schema
model (tenant Default model, then the cheapest capable enabled model); the judge agent caps output at 4,096 tokens. Judges are admitted, reserved and settled exactly like candidates.

### Unknown or uncertain paid outcomes

- **Budget authority.** A call that reached `dispatchable` keeps its Redis hold (the estimate) until a durable
  outcome settles it. A crash, lost response or unparseable receipt leaves the evidence `unknown`/`dispatchable`
  and never invents a charge (`tests/integration/test_provider_dispatch_crash_boundary.py`). The hold keeps reducing
  the remaining budget, so uncertain spend is accounted conservatively.
- **Evaluation records.** An attempt that was `running` when its worker stopped or when the run was cancelled
  becomes `unknown` with `error_category=unknown_outcome`, and the recovered job does not dispatch it again
  (`EvaluationRunService.fail_run` / `cancel_run`,
  `test_recovered_run_marks_interrupted_judge_unknown_without_redispatch`). A dispatched call that fails without a
  conversation, or with a timeout/network/rate-limit/unavailable category, is `unknown`. Reports show cost
  `incomplete` whenever any recorded conversation lacks execution metrics.
- **Observed locally (section 4):** after a worker `kill -9` during four in-flight candidate calls, the four
  attempts became `unknown`, no call was sent again, the report showed `total_cost.status = "incomplete"`, and the
  preflight showed the shared remaining budget still reduced by their holds.

### `AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=false`

Evals fail closed. Run creation, the three rerun routes, eval chat and the new preflight return
`503 Evaluation runs require enforced user and tenant budgets.` A queued job found by a worker while enforcement is
off raises before `mark_processing`; the worker terminalizes the observed queued generation through
`EvaluationRunService.fail_run`, so the run becomes `failed` and its pending attempts `not_run`, with no provider
call. Ordinary (non-eval) chat keeps working with enforcement off: it only records observe-mode holds and logs
`chat_budget_would_block`.

## 2. Run-form requirement: enforced limit and exposure before dispatch

`POST /api/v1/evals/runs/preflight` takes the same body as `POST /evals/runs`, queues nothing, and returns (values
illustrative):

```json
{
  "candidate_slots": 6,
  "judge_slots": 6,
  "max_cost_usd": "5.00",
  "budget_status": "available",
  "budget_unavailable_reason": null,
  "shared_budget": {"cap_usd": "100.00000000", "settled_usd": "1.2", "held_usd": "0.52325360",
                    "remaining_usd": "98.27674640"},
  "user_budget": {"cap_usd": "100.00000000", "settled_usd": "1.2", "held_usd": "0.14629360",
                  "remaining_usd": "98.65370640"}
}
```

- The slot counts are `questions × candidates` and one judge slot per candidate slot. A slot is one agent turn, and a
  turn can make several provider calls (up to `max_turns`, default 10).
- `shared_budget` is the funder authority that admission reserves against, meaning the enrolled
  `funder_authorities` fence cap and its live Redis `cap − settled − reserved`. `user_budget` is the user cap
  resolved by admission's own `user_cap_in_session` and the user's live Redis counter. It is `null` when the policy
  enforces no per-user cap. `read_admission_headroom` reuses admission's fence, cap resolution and counters, so
  preflight cannot disagree with enforcement. `settled_usd` is exact charges only; `held_usd` is holds on calls with
  no exact charge yet (money may have moved, never a cost); `remaining_usd = cap − settled − held`.
- `max_cost_usd` echoes the requested run cap. The run report (`GET /runs/{id}/report`) adds `max_cost_usd` and
  `run_budget` (`status`, and `limit` with the same four fields from the run counter, or `null` while the counter
  cannot be read: unknown, never zero). Run and list responses carry `max_cost_usd`.
- If admission would refuse for an unavailable authority (not enrolled, rebuilding, Redis down), the response
  reports `budget_status: "unavailable"` with the authority's reason. The slot counts are still returned.
- **No dollar estimate is returned.** The only price logic used by admission (`estimate_chat_reservation`) is
  per request. It needs the assembled request's token count, and the repository says it is not a certified bound.
  Neither the number of calls per turn nor their input size is known before the run, so an API dollar figure would be
  invented. Section 5 gives an offline estimate for planning, labelled as one.

A real PostgreSQL/Redis test covers the endpoint:
`tests/integration/test_evaluation_run_persistence.py::test_run_preflight_reports_planned_slots_and_live_admission_headroom`.
It fails on the baseline with `405`, and it fails with `1000 != 987.5` when remaining is mutated to return the cap.
The SPA/UI work to show this on the run form is not in this PR.

## 3. Spend decision memo

**Question.** Are the existing monthly user and tenant/shared budgets enough for Evals, or does a run need its own
ceiling?

**Option A: monthly user and funder budgets only (today).**
- One run can exhaust the caller's monthly allowance. With a shared/pooled funder, it can also exhaust the pool other
  users depend on until the month resets.
- It is simple. It adds no new state, and denial and recovery are proven.
- The new preflight lets the user see both limits and the slot count before dispatch.

**Option B: per-run cap reserved through the existing budget owner.**
- Add `max_spend_usd` to the run. Store a run-scoped counter, the "third counter", beside the user counter in the same
  Redis Lua reservation (`UserRedisCounter`/`FunderRedisAuthority` pattern). It would be keyed by run id, fenced by
  the same generation, and settled and released by the same delivery lane. Judge calls use the same principal, so they
  would be included automatically. An `unknown` outcome keeps its hold, which is conservative by construction.
- It bounds a single mistake, such as a 100-question × 10-model run, to a user-chosen number without touching monthly
  policy.
- Cost: a third atomic counter in admission, its reconciliation and rebuild, and a form field. That is roughly the
  size of the user-counter work (#1478), and it must be designed so that no second settlement ledger appears.

**Decision (Justin, 2026-09-26): keep the monthly user and funder budgets and add B, an optional per-run cap.**
Implemented as described in section 1 ("Optional per-run cap"). No default cap value is set; a run without
`max_cost_usd` behaves as option A.

## 4. Worker-fleet bound

### Deployment facts (read-only)

Both environments use `agentflow/modules/agentflow` through `agentflow/environments/{dev-next,prod-next}/main.tf`.
The module README says "API, background, and Slack services each run exactly one task; ... ECS target-tracking
autoscaling [is] not provisioned".

| | dev-next | prod-next |
|---|---|---|
| API service (`WORKER_MODE=web`) | `service_desired_count = 1`, no autoscaling; rolling deploy `max 200% / min 50%` | `1`, no autoscaling; `max 200% / min 100%` |
| API task CPU / memory (container) | 1024 / 3072 (768 / 2048) | 4096 / 9216 (3840 / 8192), `nofile` 65536 |
| Background worker (`WORKER_MODE=worker`) | `background_worker_desired_count = 1`; the module validation *requires* exactly 1 ("singleton-owned"); deploy `max 100% / min 0%`, so there is no overlap | same |
| Worker task CPU / memory | 1024 / 3072 | 4096 / 9216 |
| Slack socket worker | 1 task, 512 / 1024, own process | same |
| Processes per task | image CMD `uvicorn --workers 1`, so 1 | 1 |
| Batch worker location | only the dedicated background service; the API runs `WORKER_MODE=web` (validation-enforced) | same |
| `AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED` | `true` | **unset, so `false`**: every Eval route returns 503 in prod-next |
| `BATCH_WORKER_MAX_BACKGROUND_TASKS`, `EVALUATION_CANDIDATE_CONCURRENCY_LIMIT`, `LLM_CONCURRENCY_LIMIT`, `LLM_RATE_LIMIT_RPM_PER_*`, batch lease settings | not set, so code defaults apply | not set, so code defaults apply |
| Redis | ElastiCache (module default node) | `cache.t4g.small`, 1 node |

A legacy root stack also exists in `prod-next/agentflow.tf`: `agentflow-service-prod-next`, autoscaling 1–5,
`MAX_WORKERS=4`, and its own ECR repository `agentflow-prod-next`. It sets no `WORKER_MODE`. The current core refuses
to start outside local development without `WORKER_MODE` (`app/lifespan.py`), so that stack cannot be running this
code. Whether an old image is still serving traffic there cannot be checked from a read-only repo. It is listed as an
open item.

### Per-process limits (core defaults, `config/settings.py`, `framework/workers/batch_capacity.py`)

| Limit | Default | Scope |
|---|---|---|
| Long-lived batch jobs, all async operations (`BATCH_WORKER_MAX_BACKGROUND_TASKS`) | 20 | per worker process, fair across tenants |
| Eval work items in flight per job (`EVALUATION_CANDIDATE_CONCURRENCY_LIMIT`, sliding window) | 8 | per eval job |
| Concurrent provider calls (`LLM_CONCURRENCY_LIMIT`, `LiteLLMService._llm_semaphore`) | 30 | per process (the registered shared service) |
| Shared RPM limiter (`LLM_RATE_LIMIT_RPM_PER_TENANT` / `_PER_USER`) | 0, disabled | cross-replica through Redis; per tenant/user, **not per provider**; fails closed if Redis fails |
| Async job claim lease / heartbeat | 900 s / 30 s | stale jobs are requeued with a new claim generation after lease expiry |

### Fleet upper bound (current deployment)

| Traffic | Bound on concurrent provider calls | Derivation |
|---|---|---|
| Eval candidate and judge turns | **≤ 30**, and ≤ 160 eval turns open | 1 worker process × 30-call semaphore. Turns: 20 jobs × 8 per job. |
| One eval run | ≤ 8 turns at a time | sliding window: the worker claims the next item as each finishes; within a turn, calls run one after another unless the agent fans out to sub-agents |
| All AgentFlow chat (API + worker + Slack) | ≤ 90, briefly ≤ 120 during an API rolling deploy | (1 API [+1 during deploy] + 1 worker + 1 Slack) × 30 |

Each bound is per provider in the worst case, where every call targets one provider. Provider rate limits are per
organization key. The platform keys are shared by every tenant, so the fleet total, not a per-tenant share, is what
must stay under a provider's limit.

**Is the shared RPM limiter required?** Not with the current topology. The eval path is capped at 30 concurrent calls
by a singleton worker. With agent calls that average ≥ 4 s, that is ≤ 450 requests/minute. That stays below the tier
limits noted in `config/settings.py` (OpenAI Tier 2 at 500 RPM, Anthropic Tier 2 at 1,000 RPM), and the Gate 6
matrix itself runs ≤ 8 concurrent turns. Justin should confirm the actual organization tiers (owed). If limits are
needed later:

- The limiter counts per tenant and per user across all providers. It cannot express a per-provider limit, and a
  per-tenant limit does not bound the multi-tenant total. The safe setting is
  `LLM_RATE_LIMIT_RPM_PER_TENANT = floor(0.5 × min(provider org RPM) / expected concurrently active tenants)`.
  For example, with OpenAI Tier 2 at 500 RPM and two active tenants, that is 125.
- Leave `LLM_CONCURRENCY_LIMIT` at 30. For the current single-worker topology, lower it only if 429s are measured.
- Add replicas or autoscaling only after recomputing (replicas × 30). No distributed semaphore is needed or proposed.

### Integration acceptance (real PostgreSQL, no paid calls)

| Behavior | Authoritative test | Result |
|---|---|---|
| Two independent workers race and claim one job once | `tests/integration/test_processing_ownership.py::test_concurrent_workers_can_claim_a_queued_job_only_once` | pass |
| A stale claim generation cannot mutate recovered work | `test_reclaimed_job_rejects_every_old_claim_mutation`, `test_reclaimed_job_rejects_old_claim_item_writes_atomically`, `test_async_recovery_requeues_unfinished_attempt_and_fences_old_worker` | pass |
| Restart mid-page keeps interrupted work `unknown` and does not dispatch it again | `tests/integration/test_evaluation_run_persistence.py::test_recovered_run_marks_interrupted_judge_unknown_without_redispatch` | pass |
| Cancellation mid-page keeps the known/unknown distinction | **strengthened** `test_evaluation_run_queues_matrix_and_reruns_single_attempts`: a claimed job with one `running` candidate is cancelled, which gives `running → unknown`, `pending → not_run`, and job items `cancelled` | pass; fails when cancel marks a running attempt `failed` |
| A lost provider response stays unresolved and is never charged | `tests/integration/test_provider_dispatch_crash_boundary.py` (6 tests, hard `os._exit`); eval layer: `test_dispatched_candidate_and_judge_errors_without_conversation_are_unknown` | pass |
| Two tenants' runs in one process: both progress, and each stays within the fan-out bound | **new** `test_concurrent_runs_for_two_tenants_progress_together_within_the_fan_out_bound` | pass; fails (`3 != 2`) when the page size is raised |

The new test replaces the mocked component test `test_eval_worker_pages_durable_items_and_caps_live_calls`, which was
deleted. It runs two tenants' jobs through real claims, pages and result publication, with the fan-out bound set to
2. It asserts a per-tenant high-water mark of exactly 2, a combined peak of 4 (both jobs in flight at once), and
24 chats. It also checks that every run, job, batch item, candidate and judge is `completed` in PostgreSQL.

### Operator acceptance: API and worker as separate processes

The deployment was mirrored locally: one `WORKER_MODE=web` process, one `WORKER_MODE=worker` process, a disposable
database, a private Redis, and a controlled fake provider. The fake is an Anthropic Messages endpoint that returns
billable usage. No provider key existed in the environment, so no call could reach a paid provider.

```bash
# scratchpad: fake_openrouter.py (Starlette; /v1/messages and /api/v1/chat/completions), FAKE_PROVIDER_DELAY_SECONDS
docker exec agentflow-postgres psql -U postgres -c "CREATE DATABASE evals_gate5_op_20260926"
docker run -d --name evals-gate5-redis -p 127.0.0.1:16395:6379 redis:7
export ENVIRONMENT=development LOCAL_DEVELOPMENT=true DEV_AUTH_BYPASS=true \
  DEV_TENANT_NAME=evals_gate5_op_20260926 TENANT=evals_gate5_op_20260926 \
  DATABASE_URL=postgresql://postgres:postgres@localhost:5432/evals_gate5_op_20260926 \
  REDIS_URL=redis://127.0.0.1:16395/3 AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=true \
  ANTHROPIC_API_KEY=sk-ant-fake-local ANTHROPIC_API_BASE=http://127.0.0.1:18097 \
  MODEL_CATALOG_AUTO_REFRESH=false \
  BATCH_WORKER_POLL_INTERVAL_SECONDS=1
uv run alembic upgrade head
FAKE_PROVIDER_DELAY_SECONDS=10 uvicorn fake_openrouter:app --port 18097 &
WORKER_MODE=web    .venv/bin/python -m uvicorn main:app --port 18095 --log-config config/uvicorn_logging.json &
WORKER_MODE=worker .venv/bin/python -m uvicorn main:app --port 18096 --log-config config/uvicorn_logging.json &
curl -X POST :18095/api/v1/evals/question-sets -d '{"name":"Gate5 operator","questions":[...3 questions...]}'
curl -X POST :18095/api/v1/evals/runs/preflight -d @runreq.json   # 2 Anthropic candidates
curl -X POST :18095/api/v1/evals/runs -H 'Idempotency-Key: gate5-op-3' -d @runreq.json
```

Observed through `GET /api/v1/evals/runs/{id}`:

1. **Preflight before enrollment:** `budget_status: "unavailable"`, reason "No budget authority is enrolled for the
   current month". The worker's funder lane enrolled the saved default policy about a minute later. Preflight then
   returned `available`, with a shared cap of 100 and a user cap of 100.
2. **Happy path** (`eval_ab71af739ac04b9fbc38162a`): `queued` → `running` (4 candidates running, 2 pending, which is
   the page size) → candidates `completed`, judges running → `completed`, 6/6 candidates and judges. The report shows
   accuracy and coverage of 1.0 and `total_cost.status = "available"`. After the run, preflight showed the shared
   remaining budget at 99.41, reduced by settled and still-held reservations.
3. **Attempt failures** (`eval_5b112d622f554c829bdf6b85`): one candidate model was disabled by tenant policy
   (`model_policy`, `failed`). The run still reached `completed`, with all six attempts `failed` and judges `not_run`.
   A run only becomes `failed` for orchestration failure or a stopped worker. Attempt failures leave the run
   `completed`.
4. **Worker crash and recovery** (`eval_eb702b20e03445ff8662de94`, fake delay 10 s): 4 candidates were `running` and
   4 provider requests were in flight when the worker got `kill -9`. The run stayed `running` and the job stayed
   `processing` with a live lease. A restarted worker left it alone until the lease expired. The 900 s wait was
   replaced by setting `lease_expires_at` into the past. Stale recovery then requeued the job as claim generation 2.
   The 4 interrupted candidates became `unknown` (`unknown_outcome`) and their judges `not_run`. Only the remaining
   2 candidates and 2 judges were dispatched: the provider log went from 4 to 8 requests. The job ended `completed`
   6/6, the run `completed`, and the report `total_cost.status = "incomplete"`, with coverage 1/3 per candidate.

## 5. Gate 6 preparation (no paid run was made)

### Blockers found

1. **Gemini is blocked under enforced budgets.** `estimate_chat_reservation` supports only
   `{openai, anthropic, bedrock, openrouter, xai}` (`framework/billing/request_price_ceiling.py:66-73`). Gemini's
   provider id is `google`, so every Gemini call raises `AuthorityUnavailable` → `BudgetEnforcementUnavailable`
   before dispatch. Evals require enforcement, so a Gemini candidate cannot run. `xai` was added to this set only in the
   uncommitted snapshot. `google` needs the same change: its code-catalog rate card already has input and output token
   rates ($2/M and $12/M for `gemini-3.1-pro-preview`). Otherwise the matrix has to report Gemini as unsupported.
2. **prod-next has enforcement off**, so Gate 6 must run on dev-next or locally.
3. **OpenRouter exact-receipt capture needs checking against a real stream.** In local acceptance, with an
   OpenRouter-style SSE stream carrying `usage.cost` on the terminal chunk, `install_openrouter_exact_receipt_adapter`
   attached the receipt to the parser's chunk. The agent path still raised `ProviderCostReceiptMissingError` after
   dispatch. The integration tests mock `litellm.acompletion` above the HTTP/stream layer, so they cannot catch this.
   It may be a fidelity gap in the fake or a real defect. Run one cheap OpenRouter candidate turn before the matrix.

### Candidate catalog (code catalog; tenant policy and credentials decide availability at runtime)

The code catalog offers these models per family, from `framework/llm/model_registry.py` `get_supported_model_ids()`.
Availability for a signed-in tenant is decided by its model policy and a provider probe in `GET /api/v1/models`
(`app/endpoints/meta.py`). Locally, `openrouter/qwen/qwen3.7-max` was disabled by the default tenant policy.

- OpenAI: `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-5.5`, `gpt-5.5-pro`, `gpt-5.6-{luna,sol,terra}`
- Anthropic: `claude-sonnet-4-6`, `claude-sonnet-5`, `claude-opus-4-6..4-8`, `claude-opus-5`, `claude-haiku-4-5`, `claude-fable-5`, `claude-mythos-5`
- xAI: `grok-4.3`, `grok-4.20*`, `grok-4-1-fast-*`, `grok-4`, `grok-3*`
- Gemini (`google`): `gemini-3.1-pro-preview`, `gemini-3.5-flash`, `gemini-3-flash-preview`, `gemini-2.5-*` (blocked, see above)
- OpenRouter OSS: `qwen/qwen3.7-max`, `deepseek/deepseek-v4-pro|flash`, `z-ai/glm-5.2`, `moonshotai/kimi-k3`, `meta-llama/llama-3.3-70b-instruct`, `openai/gpt-oss-safeguard-20b`, `mistralai/mistral-large-2512`

### Exposure estimate (offline; planning figure, not a bound)

The per-call figure below is admission's own reservation (`estimate_chat_reservation`), run on the code-catalog rate
card with `max_tokens = 16384` for agents and `1400` for the judge. Gemini is computed by hand because admission
refuses it. Per slot, the table assumes the default 10 agent turns, each a full reservation. The judge is one call.
The table shows input sizes of 30k and 100k tokens per call. Real answer-only turns use 1–3 calls, so actual spend
should be much lower. Tool results and long traces can exceed 100k tokens.

| Candidate (one per family) | Input $/M | Output $/M | Per call @30k / @100k | 3 questions × 10 calls @30k / @100k |
|---|---|---|---|---|
| `openai/gpt-5.4` | 2.50 | 15.00 | $0.321 / $0.496 | $9.62 / $14.87 |
| `anthropic/claude-sonnet-4-6` | 3.00 | 15.00 | $0.336 / $0.546 | $10.07 / $16.37 |
| `xai/grok-4.3` | 1.25 | 2.50 | $0.078 / $0.166 | $2.35 / $4.98 |
| `gemini/gemini-3.1-pro-preview` (blocked) | 2.00 | 12.00 | $0.257 / $0.397 | $7.70 / $11.90 |
| `openrouter/qwen/qwen3.7-max` | 1.475 | 4.425 | $0.117 / $0.220 | $3.50 / $6.60 |
| Judge `openai/gpt-5.4-mini` × 15 | 0.75 | 4.50 | $0.029 / $0.081 | $0.43 / $1.22 |
| **Total (15 candidate + 15 judge slots)** | | | | **$33.68 / $55.94** |

Both totals fit under the $100 default monthly caps. Preflight must show at least ~$56 remaining on both limits before
the run starts.

### Runbook (owed to Justin; paid)

1. Deploy or start the cumulative stack on dev-next or locally with `AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=true`.
   Resolve blocker 1 or accept Gemini as "unsupported". Pin the judge by passing
   `judge.model_id` on the run (or set the tenant Default model with `PUT /api/v1/llm/config/default-model`).
2. Confirm the models are enabled: `GET /api/v1/models?scope=tenant` must list all five chosen candidate ids.
3. Create a question set with three questions: answer-only, a safe live tool read, and a live read plus an operation
   mocked by the selected eval environment.
4. `POST /api/v1/evals/runs/preflight` with the five candidates. Record `candidate_slots = 15`, `judge_slots = 15`,
   and both `remaining_usd` values. Stop if either is below $56.
5. Run one OpenRouter candidate turn alone to clear blocker 3. Stop if it fails with `model_policy`.
6. `POST /api/v1/evals/runs` with an `Idempotency-Key`. Poll `GET /runs/{id}` and take screenshots of setup,
   progress, Results charts, and one candidate and one judge conversation.
7. Record from `GET /runs/{id}/report`: per-candidate cost/time/tokens and completeness, `total_cost`, and wall-clock
   time. Rerun preflight to capture the settled change in remaining budget. Report provider errors separately from
   judge disagreement and incomplete usage.

## 6. Defects found

- **Post-dispatch missing-receipt failures read as "known, no charge", and cost shows $0.00 "available".**
  `ProviderCostReceiptMissingError` subclasses `ModelPricingMissingError` (`framework/llm/litellm_service.py:2738`).
  The shared classifier maps it to `model_policy` (`framework/services/agent_chat_error_classifier.py:27-38`, "before
  or after dispatch"). Evals list `model_policy` in `_KNOWN_NO_GENERATION_ERROR_CATEGORIES` (`app/endpoints/evals.py`,
  line 126 on the snapshot), so the attempt becomes `failed`. Locally, two runs whose six OpenRouter calls reached the
  provider (evidence left `unknown`/`dispatchable`) reported `total_cost = 0.0, status "available"`. It should be
  `unknown` and `incomplete`. This belongs to body 3 (failure taxonomy and cost completeness) and is **not fixed
  here**.
- Gemini admission gap and prod-next enforcement: section 5.
- If the RPM limiter is enabled, `LLMRateLimitExceeded` is raised before dispatch. Evals map `provider_rate_limit` to
  `unknown`, so check that local limiter denials are not reported as possibly-charged before enabling it.
