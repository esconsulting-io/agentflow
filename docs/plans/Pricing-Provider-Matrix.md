# Pricing provider matrix (2026-09-26)

What is tested for each spend-affecting path, and why the untested cells are open. The rows are provider × pricing mode × stream mode. The columns are the call's outcome. Every cell follows one contract, written in `docs/provider-pricing-verification.md` on #1441. A charge is either **known** (the provider's exact receipt, or the captured rate card priced over the provider's usage) or **unknown**. An unknown charge means the call was dispatched but its exact charge cannot be established. It stays `unknown` with its budget hold, and no estimate is settled into the ledger.

Legend:

- **R**: an integration test replays a **recorded real provider response** through real LiteLLM, the runtime, PostgreSQL and the Redis funder
- **I**: an integration test on real PostgreSQL and Redis, with a hand-built provider response
- **C**: a component test with mocked provider chunks or responses and a mocked usage writer. It proves AgentFlow's logic but not LiteLLM's decoding.
- **—**: untested; the reason is in the notes

Test locations: `pcp` = `tests/integration/test_provider_cost_persistence.py`, `cpa` = `tests/integration/test_catalog_priced_model_availability.py` (#1595), `core` = `tests/component/llm/test_litellm_service_core.py`, `cancel` = `tests/component/llm/test_litellm_stream_cancellation.py`, `gpc` = `tests/component/llm/test_gemini_prompt_cache.py`, `resp` = `tests/component/llm/test_litellm_responses_api.py`, `eval` = `tests/integration/test_evaluation_run_persistence.py` (this PR).

| Provider | Pricing mode | Stream | Success (text) | Tool call | Provider error after dispatch | Timeout / stall | Cancel / early close |
|---|---|---|---|---|---|---|---|
| openai | rate card (code) | non-stream | I `pcp::test_direct_provider_rate_card_charge…[openai]`; C `core::test_non_stream_completion_enqueues_usage_event` | — ¹ | C `core::test_failed_application_outcome_with_exact_provider_charge_settles_spend` | — ² | n/a |
| openai | rate card (code) | stream | C `core::test_production_rate_card_stream_rejects_locally_counted_tokens` | — ¹ | C `core::test_partial_stream_records_a_flagged_ceiling…` (unknown, never settled) | C `core::test_inter_chunk_stall_still_raises_idle_timeout…` | C `cancel::test_stop_during_usage_write_finishes_run_before_accounting` |
| anthropic | rate card (code) | non-stream | I `pcp::test_direct_provider_rate_card_charge…[anthropic]`; C `core::…effective_service_tier_for_unsupported_provider` | — ¹ | — ³ | — ² | n/a |
| anthropic | rate card (code) | stream | — ⁴ (the audit's B1 cache-write split is a known defect) | — ¹ | — ³ | — ² | — ³ |
| google (`gemini/`) | rate card (code) | non-stream | I `pcp::test_direct_provider_rate_card_charge…[google]`; C `gpc::test_non_stream_gemini_usage_is_billed_at_cached_rate…` | — ¹ | — ³ | — ² | n/a |
| google (`gemini/`) | rate card (code) | stream | C `gpc::test_streaming_gemini_usage_is_billed_at_cached_rate` | **R** `cpa::test_recorded_gemini_tool_call_settles_at_the_code_rate_card_to_the_cent` (thinking tokens billed as output) | — ³ | — ² | — ³ |
| xai | provider receipt (ticks) | non-stream | I `pcp::test_xai_tick_receipt_flows_exactly…`; C `core::test_non_stream_xai_completion_without_exact_receipt_never_uses_catalog_cost` | — ¹ | C `core::test_non_stream_xai_invalid_receipt…` | — ² | n/a |
| xai | provider receipt (ticks) | stream | — ⁵ | — ¹ | — ³ | C `core::test_interrupted_xai_stream_bounds_spend_without_trusting_the_subtotal` | — ⁵ |
| openrouter | provider receipt (`usage.cost`) | non-stream | **R** `pcp::test_recorded_openrouter_tool_call_settles_its_exact_receipt[non_stream]`; **R** `cpa::test_catalog_only_models_are_offered_enabled_and_dispatched…` | **R** same (both recordings are tool calls) | **R** `pcp::…without_its_receipt_is_an_unknown_charge…` (streamed, receipt removed); **R** `eval::test_recorded_provider_charge_is_known_or_unknown…` (non-stream, receipt removed: attempt `unknown`, cost `incomplete`) | — ² | n/a |
| openrouter | provider receipt (`usage.cost`) | stream | **R** `pcp::…[stream]` | **R** `pcp::…[stream]` | **R** `pcp::…without_its_receipt_is_an_unknown_charge…` | **R** `pcp::…stalls_before_its_receipt_stays_unknown…` | **R** `pcp::…[stream_closed_after_first_chunk]`; C `cancel::test_stop_returns_before_silent_receipt…` |
| bedrock | rate card (AWS price list or extension) | non-stream | I `pcp::test_direct_provider_rate_card_charge…[bedrock]`; C `tests/component/llm/test_extension_model_pricing_dispatch.py` | — ¹ | — ³ | — ² | n/a |
| bedrock | rate card (AWS price list or extension) | stream | — ⁶ | — ¹ | — ³ | — ² | — ³ |

Responses-API transport (OpenAI, xAI): C `resp::test_non_stream_cost_uses_effective_service_tier`, `resp::test_non_stream_responses_invalid_receipt_fails_without_zero_cost_usage`, `resp::test_previous_response_id_not_found_records_non_stream_failure_usage`. Streamed Responses-API spend has component coverage only.

Classification of every outcome, across all providers: `tests/component/endpoints/test_evals_endpoint.py::test_terminal_candidate_chat_outcome_is_not_recorded_as_success`. Post-dispatch accounting failures (`ProviderCostReceiptMissingError`, `LLMUsageAccountingError`, `ProviderBillableUsageMissingError`, `StreamTokenCountingError`) become `unknown`/`charge_unknown`. Cap refusals become `failed` with `user_budget`, `tenant_budget` or `run_budget` (#1593).

## Notes on untested cells

1. **Tool calls for rate-card providers.** A tool call is billed as ordinary output tokens, and no AgentFlow code path prices it differently. So a recorded tool-call response adds little over the text case. It was recorded only for OpenRouter (the receipt path) and Gemini (to check that thinking tokens are billed as output). Each paid recording costs money; the rest were not made, within the "few cents" budget.
2. **Provider timeout before any chunk.** The provider never answered, so admission holds the ceiling and recovery parks the attempt `unknown`. The recovery lane is covered by `tests/integration/test_funder_recovery.py` and `tests/integration/test_provider_dispatch_crash_boundary.py`. No provider-specific cell exists.
3. **Provider error after dispatch, and cancel, for direct providers.** The logic is provider-independent, and its OpenAI (C) and OpenRouter (R) cells cover it. Per-provider error shapes decoded through real LiteLLM (Anthropic `overloaded_error`, Gemini `RESOURCE_EXHAUSTED`, Bedrock throttling) are not recorded, because they cannot be produced on demand without abusing a paid account.
4. **Streamed Anthropic.** The pricing audit (#1592, B1) shows that LiteLLM's stream merge drops the 5m/1h cache-write split, so 5m writes are priced at the 1h rate. #1594 fixes the related cache meters. A recorded Anthropic stream should land with that fix.
5. **Streamed xAI success and close.** xAI's streaming subtotal is not a receipt until the terminal chunk. Only the interrupted case has a test. A recorded xAI stream is owed: no xAI key was available to this work.
6. **Streamed Bedrock.** This needs AWS credentials for the Xplor-style extension funder. None were available locally.

**Tenant mode.** Every R and I cell runs in platform mode. BYO mode shares the same charge-plan capture, admission and settlement code: BYO calls count against the user and funder caps exactly like platform calls (decision recorded 2026-09-26). But BYO end-to-end, and a BYO tenant with an extension-owned funder under load, are owned by the load-verification work item. They are not covered here.
