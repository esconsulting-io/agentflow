# Wave 5 — billing track (`integration/w5-billing`)

Start: `4e7a2d211af891e1cb6cc1343be2f6d763553790` (Alembic head `0307_evaluation_lab_configurations`). Owner decision 19:
rebuild #1449 on HEAD's billing design (admission-time request pricing #1813, catalog rate-card authority #1572,
lines checked against the attempt snapshot rather than priced from it). Carried as extensions of HEAD's mechanisms;
#1441 (+ `_base_hidden_params` fixup), #1594, #1595, #1605, #1606, #1962 untouched. Alembic range 0318–0322: **no
migration needed** (attempt evidence is JSON; head stays `0307`).

| PR | Title | Commit(s) | Verdict | Re-cut + rework fix | Tests run |
|---|---|---|---|---|---|
| #1449 | feat(billing): roll immutable pricing through paid exits | `18ba4b1007`, `7b359089c3`, fixup `702200919c` | REWORK (rebuilt on HEAD, not picked) | Worked the six next-attempt steps of the W3 row. **(1) pricer** — owner chose HEAD: settlement still prices through `_cost_breakdown_for_exact_model`/the captured card and `LlmUsageOutboxPayload` fences every rate-card line with `contains_charge_line`; the PR's `AttemptPriceSnapshot.price_execution()` is not carried. **(3) provider batches — the known gap, closed** (`18ba4b1007`): HEAD refused every native batch since #1478 (`_require_provider_batch_admission_support`, deleted). A batch job is now one admitted paid exit: `arm_provider_dispatch_accounting(operation="provider_batch")` (new `PROVIDER_BATCH_DISPATCH_OPERATION`, priced as `chat_completion` at `service_tier=batch`, follows the chat enforcement switch like the local batch path) counts every item's input tokens and holds `estimate_provider_batch_reservation` = Σ per-item `estimate_chat_reservation` (item tier + the batch's single `max_tokens`); `_admit_prepared_attempt` re-derives it from `reservation_estimate={"item_input_tokens":[…],"output_tokens":n}`. Admission runs under the job's verified `metadata.budget_context` and the owner's internal-proxy principal (`process_provider_batch_submission(..., user_id)`, worker passes `created_by_user_id`), key `provider_batch_usage_{job_id}:{claim token}`. Order: admit → checkpoint (charge plan + `agentflow_dispatch_attempt` ref, both required) → `submit_provider_batch(job_id, request, credential_params)` sends with the **captured** credential (the PR's `_required_captured_api_key` intent: HEAD re-resolved the model and key via `resolve_tenant_api_key`/env, so the billed credential version could differ from the one sent). Lost claim / pre-send failure / `ProviderBatchNotAcceptedError` → `record_provider_attempt_failure(no_spend_proven=True)` (attempt `rejected`, hold released); ambiguous send keeps the hold (funder recovery parks it `unknown`). Settlement loads the attempt from the checkpoint (`load_provider_dispatch_attempt`, new) and records against it, so every line must be a snapshot rate and the hold swaps for the settled charge. Dead `checkpoint_provider_batch_budget_attempts` deleted. **(4) inventory** (`7b359089c3`): `3b60901e2c` re-derived from HEAD's transport owners (chat ×2, Responses ×2, probe, 3 embedding exits, rerank, xAI TTS, provider batch; raw-owner counters incl. `_aembedding_single_attempt`, nested `_open_*_stream`, `acreate_batch`); stream retries assert a distinct `…:retry:N` attempt per provider call. **(2) `ArmedProviderSend`/`bind_provider_send` — SUPERSEDED** by HEAD's lifecycle: arm (`pre_dispatch`) → funder admission commits `dispatchable` with the hold in one transaction → send, and `transition_attempt_in_session` rejects a settlement whose snapshot/provider/installation/billing scope/credential version differ from the evidence; every non-batch exit already sends with the same `credentials` object its charge plan captured (checked: probe, 3 embedder sites, reranker, TTS plan key check). **(5) quality issues** — none exist on HEAD (`search_units or …`, `_rerank_input_token_bound`, lenient `getattr(…price_snapshot…)` were the PR's own code), nothing to drop. Not carried (design conflicts per W3 row, owner chose HEAD): control-DB `get_effective_rate_card` authority (b), `request_ceiling_usd` on `ProviderChargePlan` / conservative ceiling snapshots (c), `requires_price_snapshot=rate_card is not None` (d — HEAD already refuses any armed dispatch without a snapshot), embedder/reranker/TTS/probe snapshots (on HEAD via arming). CROSS-TRACK: `framework/llm/litellm_service.py` (`PROVIDER_BATCH_DISPATCH_OPERATION`, batch branch in `arm_provider_dispatch_accounting`), `framework/budget/funder_admission.py` (batch estimate re-derivation). EXT: `submit_provider_batch(*, job_id, request, credential_params)` (was `tenant_id`; no re-resolution); `process_provider_batch_submission(job_id, request_payload, tenant_id, user_id)`; `checkpoint_provider_batch_submission_intent(..., execution_charge_plan, dispatch_attempt)` both required; `checkpoint_provider_batch_budget_attempts` removed; new `load_provider_dispatch_attempt`, `estimate_provider_batch_reservation`, `PROVIDER_BATCH_DISPATCH_OPERATION`; `execution_mode="provider_batch"` jobs are accepted again (validate no longer 400s) and fail at submission on budget denial; provider-batch usage key `provider_batch_usage_{job_id}` → `provider_batch_usage_{job_id}:{claim token}`; dispatch evidence `operation="provider_batch"` with `reservation_estimate.item_input_tokens`. | unit `test_provider_batches` (106), `billing/test_request_price_ceiling` (45), `test_litellm_pricing_guard` (25), component batch + llm + billing (1551 passed; 3 pre-existing `test_batch_worker_capacity` failures also red on the base SHA); DB `test_provider_batch_admission` (new, 3), `test_provider_poll_ownership` (4) — see gate |

### Track gate

- `uv sync --locked` clean (no `uv lock`), `uv run ruff check .` clean, `ruff format --check .` 3080 files formatted,
  `uv run alembic heads` → `0307_evaluation_lab_configurations` (one head; no migration in this track).
- `make test-quick`: **13,911 passed, 0 failed** (first run, concurrent with the DB suites, stopped `-x` on the
  load-sensitive 30 s subprocess timeout in `test_extension_startup_order`; re-run alone green).
- Pre-existing, not touched: `tests/component/batch/test_batch_worker_capacity.py::test_background_capacity_rejects_invalid_setting`
  (3 params) fails identically on the base SHA `4e7a2d211`.

### DB-backed tests (run at track end on disposable pg16 + redis 7)

Disposable `pgvector/pgvector:pg16` (127.0.0.1:55318) + two `redis:7` (56318 main group, 56319 switch group); env
`DATABASE_URL=postgresql+asyncpg://agentflow:agentflow@…/postgres`, `REDIS_URL`, `BUDGET_TEST_REDIS_URL`,
`PROVIDER_ACCOUNTING_TEST_REDIS_URL` (db 15), `DEV_AUTH_BYPASS=true`, dummy `OPENAI_API_KEY`; containers removed after.
- Main group: `test_provider_cost_persistence`, `test_catalog_priced_model_availability`, `test_budget_*` (incl.
  `test_budget_hold_release`), `test_funder_*` (incl. `test_funder_dispatch_wiring`, `test_funder_recovery`),
  `test_durable_attempt_evidence`, `test_execution_charge_persistence_postgres`, `test_provider_batch_admission` (new),
  `test_provider_poll_ownership`, `test_provider_dispatch_crash_boundary`, `test_processing_ownership`:
  **322 passed / 3 failed** → 2 were this track's own (`test_processing_ownership` provider checkpoints missing the
  now-required `dispatch_attempt`; fixed in `702200919c`, file re-run 20 passed); 1 order-dependent
  (`test_budget_reporting_unavailable_authority::test_tenant_reporting_survives_unenrolled_authority` → 503 "Cost
  reporting coverage is refreshing" only in the combined run; passes alone on this branch and on the base SHA).
- `test_chat_budget_enforcement_switch.py -n 8`: **17 passed**.
- For the join's wave-end gate: the new `tests/integration/test_provider_batch_admission.py` plus the edited
  `test_provider_poll_ownership.py` and `test_processing_ownership.py`.

### Notes / owner questions

- Provider batches are admitted with HEAD's normal funder lifecycle, so an in-flight batch's attempt is parked `unknown`
  by funder recovery after 5 min and its hold expires after `AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS` (24h) if the batch
  has not settled; a later settlement still corrects it. Batches near the 24h provider window can therefore run past
  their cap protection. Owner: accept, or give provider-batch attempts a longer hold window?
- `validate_provider_batch_request` / poll / cancel still resolve the API key through `resolve_tenant_api_key` + env
  fallback (only the paid send uses the captured credential). Not changed here.
