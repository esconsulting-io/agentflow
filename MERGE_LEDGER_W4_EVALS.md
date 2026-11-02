# Merge ledger — Wave 4 evals (`integration/w4-evals`)

Start: `aa8012e48a9d0d5bb8c453688c8cf47d570882ed` (= `integration/syncly-2026-11` after the Wave 3 wave-end DB gate,
Alembic head `0291_funder_hold_expiry`). Owner decision D1: evals ship. Prefix range 0300–0309.
PR: `esconsulting-io/agentflow#1843` @ `ce4082877bb314c7aa2a6778bb1144ffd3c1adfa` (586 files, 198 own commits +
a 555-file checkpoint merge `651ef2ec09`), merged with `git -c rerere.enabled=false merge --no-ff`.

| Commit | Kind | What |
|---|---|---|
| `c18ff82fcd` | merge | #1843 re-integrated onto HEAD's shape (104 conflict files; policy below) |

## Conflict policy (deliberate re-integration)

HEAD's shape wins everywhere outside evals; the evals feature is carried onto it. The PR branch bundles stale
copies of non-eval PRs that HEAD integrated differently (re-cut, superseded or deferred) — those were dropped
wholesale in favour of HEAD:

- Budget/billing: #1594 (cache-write pricing), #1596 D1 (unestimated-chat bind, superseded by ES-473 #1799;
  also its C5 `pending_spend_usd` removal and `get_live_budget_reservation_balances` deletion), #1602 (budget load
  lab: `docs/plans/Budget-Accounting-Load-Verification.md`, `tests/performance/budget_load/*`,
  `tests/fixtures/budget_load/*`), #1605/#1606 (`0245_budget_funding_provider`, `0246_funder_hold_expiry`,
  `framework/budget/unknown_holds.py`, budget tests), KB-job budget funding in `batch_worker`.
- Pricing/catalog/LLM: #1624 (OpenRouter reasoning catalog + fixtures), #1441's competing receipt adapter
  (`model_response_creator` wrapper), litellm `_sent_reasoning_effort`/chain-reset hunks (HEAD's W3-LLM cluster).
- Runtime: #1631 artifact-contract repair, #1633 tool-schema copy, #1634 NUL handling, structured-output
  `ResponseOutputLimitExceeded`, context-usage snapshot gating, `AGENT_REQUEST_MESSAGE_MAX_CHARS` 262144
  (HEAD keeps 32000), the `_apply_root_agent_selection_for_turn` refactor, artifact CDATA parsing, approval-preview
  runtime field, wiki/edit-settings/goal-primitive tool edits.
- Prompts: tool-guidance rule 9 / search-before-concluding / parallel-search / `51-next_step` blocks, the
  `wrap_prompt_block` blank-line format, request-scoped prompt-row and guardrail caches (HEAD keeps its shared TTL
  caches), resource-catalog formatting.
- Catalog: capability bundles (`framework/services/agent_resource_dependencies.py`, artifact `required_tools`/
  `required_skills`, prompts.py/management.py/edit_settings resource selection) — HEAD's #1946/#1884 convergence
  (`expand_required_tool_ids`/`resolve_agent_tool_snapshot`) restored where the auto-merge had silently dropped it
  (`subagent_service.py`, `shared.py` detach path).
- Agent turn default: `DEFAULT_MAX_TURNS` stays 25 (`0249_default_max_turns_20` and its test dropped).
- Migrations: `0214_agent_run_conversation_origin` marker + `0216` edit (HEAD has `0274_agent_run_conversation_origin`),
  `0239_remove_retired_detected_timezone` (non-eval data cleanup).
- CI scaffold: `.github/workflows/*`, `scripts/run_ci_tests.sh` (retired #1844 policy).

Eval-owned code kept from the PR and rebuilt on HEAD: `framework/evals/*` (environment dispatcher with durable
sessions, mocks, judge input, question sets), `eval_environments/` (PR's rename of `eval_fixtures/`; the old
`eval_fixtures/` tree, `builtin_fixture_sets.py`, `live_tools.py`, `graphql_bridge.py`, `generate_core_100.py` and
`test_eval_fixture_dispatcher.py` deleted as the PR intends), `app/endpoints/{evals,agent_lab_evaluations,
evaluation_configurations,internal_evals,eval_tool_behavior}.py`, the evaluation services, the Agent Lab
lanes→responses rewrite, run budgets in funder admission/delivery/reconciliation, experiment origin + evaluation
service owner in conversation listing/search/recall, eval clock (`eval_environment_now`) at every `<sent_at/>`
source, eval mock gating in `Tool.run`/`ToolExecutor`/MCP/KB/shared grants, `supports_evaluation` prompt blocks.

HEAD features ported into the eval code: #1794 Tasks catalog (dispatcher keeps the PR's newer refuse-duplicate
create path), `_argument_differences` mismatch message (#1794), get_url_context `sources` row key (#1694),
#1788 Slack eight-tool shapes (`search_slack_conversations`, `read_slack_conversation`, `{conversation,text,time}`
rows) in the core generator, #2014 shorthand memory (`injected_core_memories` → `user_memory` now
`supports_evaluation=True` and renders only environment rows in evaluations), workflow-event catalog eval bypass,
#1771 bulk Lab run-state reads and #1775 Lab resource-id reads (PR's full-catalog resolution context replaced),
#1829 retrieval_mode/kb_retrieval_options and KB-scope authorizer on Lab promotion, #2010 admission
(`_admit_and_prepare_chat_turn` carries `eval_environment`), `NON_INTERACTIVE_ORIGIN_TYPES` + experiment for
memory suppression and recall exclusion.
| `b9953ec8e6` | fixup | Alembic: linear chain 0300–0307 onto `0291_funder_hold_expiry` (below) |
| `4f0bf01bd0` | fixup | Reviewer blockers, HEAD tool catalog in eval content, regenerated environments |
| (this commit) | fixup | Wave-4 gate: DB-backed eval tests fitted to HEAD contracts; processing-tenant model-policy restore |

## Alembic

#1843's 30 evaluation step revisions (0238…0272, four lineage-join merges 0257/0263/0267/0271 joining old main
heads 0244/0251/0260) consolidated into a linear chain on `0291_funder_hold_expiry`:
`0300_agent_lab_candidate_response_contract` (0238 verbatim + legacy target-id canonicalization) →
`0301_experiment_origin` (0240+0241 collapsed onto HEAD's origin list incl. `agent_chat`) → `0302_evaluation_runs`
(0242–0246) → `0303_evaluation_question_sets` (0247–0249) → `0304_evaluation_attempt_lifecycle` (0251–0255) →
`0305_evaluation_run_spend_cap` (0258+0259, CONCURRENTLY index) → `0306_evaluation_judges` (0260, 0264–0266) →
`0307_evaluation_lab_configurations` (0268–0270, 0272). Step bodies kept verbatim as `_upgrade_<step>()` /
`_downgrade_<step>()`. Dropped: the four merges; backfills that only touch rows the evaluation stack itself creates
(0250, 0256, 0261, 0262 — no database on this lineage has them); non-eval `0214_agent_run_conversation_origin` marker
(HEAD has `0274_…`), `0239_remove_retired_detected_timezone`, `0245_budget_funding_provider`/`0246_funder_hold_expiry`
(HEAD's 0290/0291), `0249_default_max_turns_20`. Proof on pg16: upgrade from empty → `0307` (153 tables); the
`evaluation_*` schema is identical to the PR's own chain except `max_cost_usd` column order; downgrade runs to 0301
and stops at 0300, which is irreversible by design (as #1843's 0238). Step tests repointed (`0300`, `0301`,
`0303`, `0306`, `0307` step functions); tests of the dropped backfills and of 0239 removed. Head literal in
`test_catalog_chat_migration_merge.py` → `0307_evaluation_lab_configurations`.

## Reviewer blockers (plan D1)

1. Judge `temperature: 0` on reasoning models — REAL. Removed from `EvaluationJudgeAgent`; OpenAI reasoning judges
   pin 1.0 (every judge call logged/counted `llm.temperature_dropped`), Anthropic extended thinking rejects it.
2. Legacy `conversation_id` continuation — REAL. `/internal/evals/{id}/chat` minted a new experiment id per call, so a
   runner's follow-up turn naming its conversation was refused read-only; a follow-up now continues its
   conversation's experiment (404 for non-experiment conversations; editor access still enforced).
3. Legacy Lab sessions dropped (`approved_target_id`, Code Reviewer `agent_lab_recommendations.py:216`) — REAL.
   0300 renames targets/target_id/approved_target_id/target in place before the collapse, so pre-candidate sessions
   migrate instead of failing the upgrade; covered by a new PostgreSQL regression.
4. Experiment owner / adoption ACL — FALSE POSITIVE. Adoption requires tenant admin; agents are tenant-scoped catalog
   rows; experiment continuations check editor access before the experiment id (verified in `execution.py`).

## Eval content

Re-ran `uv run python scripts/eval/generate_core.py` and `uv run python scripts/eval/generate_misdirection.py`
(#1843 renamed `generate_core_100` → `generate_core`): core 148 scenarios / 1230 interactions, misdirection 15 /
306. No retired tool name remains in any environment or dataset.

## Gate (HEAD before ledger commit)

- `uv sync --locked` clean (no relock; #1843 adds no dependency); `ruff check .` clean; `ruff format --check .`
  3078 files; `alembic heads` = `0307_evaluation_lab_configurations`; `python -c "import app.asgi"` OK.
- `make test-quick`: **13,866 passed, 0 failed**.
- Disposable `pgvector/pgvector:pg16` + `redis:7` ×3 (env per the Wave 3 DB gate): `alembic upgrade head` from an
  empty DB → 0307 (153 tables); `scripts/sync_system_catalog.py`: 7 agents (incl. EvaluationJudgeAgent), 13 skills,
  16 artifacts, no errors.
  - Eval/Lab integration (30 files): 99 passed / 6 failed combined → every failing file passes alone
    (`test_agent_lab_read_efficiency` 4, `test_agent_lab_origin_migration` 3, `test_evaluation_run_persistence` 15):
    order-dependent leaks, same class as the Wave 3 gate notes.
  - Budget/funder/run-budget + KB (12 files): 131 passed.
  - Component/API (10 files): 407 passed / 1 failed — `test_conversations_endpoint::
    test_title_generation_preserves_existing_title_until_forced` monkeypatches `ConversationTitleService.
    _current_cache_tenant`, which does not exist on the base branch either (file and service unchanged): pre-existing.

## DEFERRED / not ported

- Goal-workflow eval boundary: #1843 deleted `framework/evals/graphql_bridge.py`, so HEAD's GraphQL fixture replay for
  the workflow-event catalog / goal primitive compile+cancel (and its tests) is gone; eval goal-wait questions now
  depend on the extension's workflow-event provider. `goal_workflow_boundary` data still generated but unused.
- `load_wiki` `argument_validator` (mocked calls pre-validated by the live tool's checks) not ported: HEAD's load_wiki
  validates at the parameter model, so mocks return the same `ToolValidationError` live calls do.
- PR `AGENT_REQUEST_MESSAGE_MAX_CHARS` 32k → 256k (eval question/chat text) not taken: HEAD keeps 32k for every chat
  request and the evals API enforces the same limit.
- Classifier categories `budget_limit`/`budget_unavailable`/`network`/`request_timeout`/`model_output_contract` not
  taken; evaluation attempt `error_category` uses HEAD's vocabulary plus the new `run_budget`.
- Eval runtime error messages are sanitized by HEAD's public error shape (`internal_error` → generic text);
  attempts keep the error type.

## EXT / wire notes

- EXT: internal eval header `X-AgentFlow-Eval-Fixture-Set` → `X-AgentFlow-Eval-Environment` (#1843); fixture-set
  registry → `framework.extensions.eval_environments` (`EvalEnvironmentContribution`, `register_eval_environment`);
  `eval_fixture_set` runtime/job payload keys → `eval_environment`; `eval_fixtures/` → `eval_environments/`
  (`ENVIRONMENT.json`); `core_100` dataset → `core`.
- EXT: `/internal/evals/{id}/chat` conversations are `experiment` origin owned by the evaluation service identity;
  follow-up turns continue by `conversation_id`.
- SPA#3487 contract: Agent Lab `lanes` → `responses` (26 endpoints, migration 0300; promote route is
  `…/messages/{message_id}/responses/{candidate_id}/promote`); new routers `/api/v1/evals`, `/agent-lab` evaluations,
  `/evaluation-configurations`; eval attempt `error_category` values follow HEAD's chat classifier (+`run_budget`);
  question/answer text ≤ 32,000 chars; `max_cost_usd` per-run cap stays optional (`null` = no cap).
- `#1735` (email eval content) is an ancestor of #1843 and rides inside it; `agentflow-extensions#151` (five-tool
  email catalog) is still OPEN, so the core email questions need EXT#151 deployed to run.

## Owner questions

1. Ship the email questions (#1735, inside #1843) before EXT#151 merges, or gate them?
2. Restore a goal-workflow eval boundary (HEAD's GraphQL replay) for goal-wait questions, now that #1843 removed it?
3. Raise the chat message limit to 256k for long eval questions (the PR's choice), or keep 32k?
