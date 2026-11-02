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
