> **Historical archive — snapshot 2026-09-28.** Retained from [Core #1589](https://github.com/esconsulting-io/agentflow/pull/1589) at `b1f0101b8b4490c126d9667f562922bd261c88d3`.
> The original text below is dated evidence, not current instructions or release verification. Its commands, links, results and open-status statements describe that snapshot; restoring it does not rerun or authorize any campaign.
> [Historical record index](README.md#historical-validation-records).

# AgentFlow Evals: paid acceptance record, 2026-09-26

**Stack under test:** core `codex/evals-runtime-policy` at `1f1ce5fd0` (PR #1585) served on `127.0.0.1:18011` with the
Syncly extension loaded from its `codex/evals-runtime-policy` worktree, budget enforcement on, live `syncly` tenant
database; SPA `codex/evals-run-totals` + uncommitted edits (snapshot `e038a7179`) in `dev-next` mode on `:8080`,
mounting the frozen `agentflow-ui` and SDK worktrees through symlinks. Signed in through the real Auth0/Google login
as the tenant owner (`google-oauth2|110290017504900316011`), so every run is owner-scoped and funded by that user's
budget authority. Screenshots and the progress log are in `~/Syncly/tickets/evals-acceptance-2026-09-26/`.

## What was run

Question sets (created through `POST /api/v1/evals/question-sets`):

| Set | Environment | Questions |
|---|---|---|
| `question_set_e32f44aae45b4190a7764557` "Gate 6 matrix 2026-09-26 A" | none (live tools) | Q1 answer-only: capital of Australia → `Canberra`. Q2 live tool: calculator 48213 × 917 → `44211321`. |
| `question_set_8bbcf7cd98104ea2b1f01e7b` "Gate 6 matrix 2026-09-26 B" | `demo` (mocks `load_wiki`) | Q3 mixed: read `projects/launch.md` with `load_wiki` (mocked), then calculator (live) items × 1000 → three items; `3000`. |

Runs (agent `MainAgent` `314c9222-…`, judge fixed at `openai/gpt-5.4-mini` by the judge agent's config):

| Run | Candidates | Result |
|---|---|---|
| `eval_2d57629553f544d79bc38bfe` | 6 models, 5 providers | 3/18 completed. 15 slots failed pre-dispatch with `model_policy`: the models were not enabled for the tenant. Run accepted them anyway. |
| `eval_4267f0f30b3d43f0acff994a` (Gate 6 matrix) | `openai/gpt-5.4-mini` (omitted), `openai/gpt-5.4-nano` (effort low), `anthropic/claude-haiku-4-5-20251001`, `xai/grok-4.20-0309-non-reasoning`, `gemini/gemini-3.5-flash`, `openrouter/deepseek/deepseek-v4-flash` | Completed in 60 s. 12/18 candidate slots completed and judged (11 pass, 1 fail). Gemini: 3 × `unknown` / `budget_unavailable`. OpenRouter: 3 × `failed` / `model_policy`. |
| `eval_90cca326756643c6beaffef2` (failure isolation) | `openai/gpt-5.4-mini`, `openai/gpt-5.6-luna`, `bedrock/ai21.j2-mid-v1` | Control lane 2/2 pass; the other two lanes rejected pre-dispatch (`model_policy`, "disabled" and "unsupported" respectively). Candidate rerun and question rerun exercised (below). |
| `eval_2388cf04c20742bf8a64de97`, `eval_0c751fca97d4418dbbaf8bb1` (supplemental) | Gemini 3.6 Flash, Llama 4 Maverick, Qwen 3.8 Max | All slots rejected pre-dispatch (tenant policy / "no active price list"); no provider spend. |

Spend, from `llm_usage_events` joined to the candidate and judge conversations of today's runs:

| Run | Usage events | USD |
|---|---:|---:|
| `eval_4267f0f30b3d43f0acff994a` | 37 | 0.2761 |
| `eval_2d57629553f544d79bc38bfe` | 9 | 0.0362 |
| `eval_90cca326756643c6beaffef2` (incl. reruns) | 8 | 0.0144 |
| Total | | 0.3266 |

The judge's 12 calls on the matrix run cost 0.0159 USD. The OpenRouter lane's spend is **not** in these totals (see finding 2).

## Gate 6 matrix outcome per provider

| Provider / model | Q1 | Q2 | Q3 (mixed) | Mean cost / attempt | Mean latency | Notes |
|---|---|---|---|---:|---:|---|
| OpenAI gpt-5.4-mini | pass | pass | pass | $0.0046 | 8.0 s | |
| OpenAI gpt-5.4-nano, effort=low | pass | pass | pass | $0.0028 | 8.6 s | reasoning variant |
| Anthropic claude-haiku-4-5 | pass | pass | **fail** | $0.0316 | 6.0 s | Judge failed Q3 for formatting: answer had bullets/commentary instead of the requested verbatim line. Content was correct. |
| xAI grok-4.20-0309-non-reasoning | pass | pass | pass | $0.0477 | 11.3 s | |
| Gemini gemini-3.5-flash | unknown | unknown | unknown | – | – | Blocked before dispatch: budget admission "has no supported admission estimate" for the `google` provider. Every Gemini model with a rate card behaves the same; the availability endpoint rejects the other Gemini ids outright. |
| OpenRouter deepseek-v4-flash | failed | failed | failed | – | – | Request **was** dispatched; OpenRouter omitted the exact cost receipt, so billing refused to record spend and the attempt was marked failed. Other OpenRouter models are rejected pre-dispatch for lacking an active price list. |

Gate 6 is therefore complete for four of the five requested provider families. Gemini and OpenRouter are blocked by
this deployment's billing/admission configuration, not by the evaluation framework, and were not substituted.

## Body 2: mixed live and mocked tools in one candidate turn

Conversation `conv_f3f517563eaf` (Q3, gpt-5.4-mini). `conversation_parts` holds exactly one `tool_request` and one
`tool_response` per call: `load_wiki` (args `{action: read, path: projects/launch.md, limit: 20}`) returned the
`demo` environment's fixture text verbatim; `calculator` (`3 * 1000`) returned the live result `Result: 3000`. No
usage event or external call exists for `load_wiki`; the judge received both calls in the execution trace JSON and
passed the answer. The same pattern held for nano, Haiku and Grok.

**UI gap:** the conversation drawer shows "Ran 1 step · Calculator · 159 ms · Success" and does not show the mocked
`load_wiki` call, because that tool's display metadata sets `show_in_timeline: false` (loader tools are hidden by
design). The stored trace and the judge input contain it; the drawer does not. The plan's acceptance bullet "both
results visible in the candidate conversation UI exactly once" is not met for tools that are hidden by display policy.

## Body 3: failure isolation and reruns

- Siblings completed while other lanes failed, in every run.
- Categories survive to the SPA attempts table: `Completed / Pass`, `Unknown · Budget service unavailable / Not run`,
  `Failed · Model policy / Not run`, judge `Fail`.
- Run and question cost/time are reported `Incomplete` while any slot is `unknown` (matrix run); the failure run,
  whose failures were all pre-dispatch, reports an available total (`0.0144 USD` after reruns).
- Candidate rerun (`POST …/candidate-attempts/{id}/rerun`) appended attempt #2 for the failed Luna lane; attempt #1,
  its conversation and the sibling rows were unchanged.
- Question rerun (`POST …/questions/{id}/rerun`) returned `409 An evaluation rerun cannot be queued while its run is
  active` while the candidate rerun was in flight, then succeeded once idle: attempt #2 for all three lanes of that
  question, gpt-5.4-mini's new attempt judged pass, the failed lanes reproduced their failure, and the report's
  scored/passed counts moved from 2/2 to 2/2 with cost per execution recomputed over both attempts.

## Findings for follow-up

1. **Run creation accepts models the tenant cannot run.** `POST /runs` validates only catalog membership
   (`SupportedModelId`), so a disabled model produces N pre-dispatch `model_policy` failures instead of a 422. The SPA
   model picker only offers enabled models, so this is API-only today, but the tenant policy check belongs in
   admission of the run request.
2. **Post-dispatch unpriced spend is reported as known zero.** The OpenRouter lane was dispatched (`[Latency] chat …
   root_call_id=agent_bb9fb084`, then `openrouter omitted the exact cost receipt … spend was not recorded`), yet the
   attempt is `failed` with category `model_policy` and the candidate report says `cost 0.0 [available]`. The plan's
   item 4 forbids exactly this inference. The attempt should be `unknown` with cost incomplete, and the category should
   not be `model_policy`.
3. **Pre-dispatch admission blocks are `unknown`.** Gemini's "no supported admission estimate" happens before any
   provider call, so the charge is known to be zero, yet the slot is `unknown` and makes the whole run's totals
   `Incomplete` permanently. Consider a distinct pre-dispatch outcome.
4. **Duplicate `model_id` is rejected per run**, so the same model cannot be compared across reasoning settings in one
   run, although the chart design encodes reasoning by marker shape.
5. **Mounted chart build:** with the UI worktree the SPA mounts today, the four scored candidates render as identical
   circles, and the two OpenAI models receive different colors, so neither provider color nor reasoning shape is
   actually encoded in what Justin sees. Body 4's legend and stable mapping work addresses this.
6. **Sub-cent costs display as `$0.00`** in the chart labels ("Cost per eligible attempt (USD): $0.00" for
   $0.0046). The audit already noted that cents rounding is not a spend cap; here it also hides the value.
7. **Hidden loader tools in the drawer** (see Body 2).

## Tenant configuration changes made during acceptance

`PUT /api/v1/llm/config/availability` on tenant `syncly`: enabled models were
`gpt-5.4-mini, gpt-5.4, grok-4.3, grok-4.20-0309-non-reasoning` before. Left enabled afterwards: those four plus
`openai/gpt-5.4-nano` and `anthropic/claude-haiku-4-5-20251001` (both proven to run). `gemini/gemini-3.5-flash`,
`openrouter/deepseek/deepseek-v4-flash`, `openrouter/meta-llama/llama-4-maverick` and `openrouter/qwen/qwen3.8-max-prime`
were enabled temporarily and disabled again.

## Body 4 render check in the real Syncly page

With the SPA worktree that links UI PR #210's build (`agentflow-ui` `codex/evals-chart-legend`, commit `370b9fd`)
served on `:8080` and the same signed-in session, Results for `eval_4267f0f30b3d43f0acff994a` renders a legend
(Provider: anthropic, gemini, openai, openrouter, xai with fixed colors; Reasoning: default = circle, low = diamond),
both OpenAI candidates share one color and the `effort: low` nano candidate is a diamond, and no quality-history panel
is shown (`body4-results-legend.png`). Finding 5 above describes the previously mounted build; #210 resolves it. The
`$0.00` display for sub-cent mean cost (finding 6) is unchanged in #210.

## Follow-ups completed after the matrix

- **Gemini lane with the admission fix (PR #1591).** Adding `google` to the chat admission estimate allowlist in
  `framework/billing/request_price_ceiling.py` and serving that branch on `:18011`, run `eval_564fb96fb875421b9a4ffc3f`
  ran `gemini/gemini-3.5-flash` on the same three questions: 3/3 completed and judged (Q1 pass, Q2 pass, Q3 fail on
  verbatim formatting), mean cost 0.0585 USD per candidate execution, mean latency 3.9 s, run total 0.1799 USD
  recorded as available. Gate 6 therefore covers OpenAI, Anthropic, xAI and Gemini; OpenRouter remains blocked by the
  missing cost receipt (finding 2) and, for other OpenRouter models, by the absent price list.
- **Browser-launched run.** From the SPA form (Datasets → Select "Gate 6 matrix 2026-09-26 B" → Runs → Run Evaluation
  with the default `openai/gpt-5.4-mini`), the SPA posted the run and `eval_2731746fd539488e88bbc020` completed: judge
  pass; `conversation_parts` for `conv_7a06f35ce9b1` hold one `load_wiki` request/response pair (mocked) and two
  `calculator` pairs (live), each stored once (`ui-launched-run.png`).
- **Rerun from the SPA.** "Rerun attempt" in the attempts row menu for the Haiku Q3 slot posted
  `POST /runs/eval_4267f0f30b3d43f0acff994a/candidate-attempts/attempt_3e7f288786ef4288ac24d1af/rerun` (202); the
  table then showed attempt 1 `Completed / Fail` unchanged and attempt 2 `Completed / Pass` (`ui-rerun-attempt.png`).
- **Total paid spend for this record:** 0.3266 USD (matrix runs and failure run) + 0.1799 USD (Gemini run) + the
  browser-launched run and SPA rerun (a few cents), all funded by the owner's budget.

## Related PRs opened on 2026-09-26

Core: #1585 (runtime-policy snapshot, base `codex/evals-fleet-admission`), #1586 (excluded multi-turn scenario count),
#1587 (failure isolation fixes and integration test), #1588 (mixed live/mock tool test and `mocked_tools` field),
#1589 (this record), #1590 (run preflight, fleet bound, spend memo), #1591 (Gemini admission). SDK #131, UI #209 and
#210, SPA #3374, extension #138. See each PR body for verification.

## Rerun on the composite build (2026-09-27 00:40 UTC)

Served `codex/evals-acceptance-composite-20260926@40f70d21f` (17 of today's PRs merged, tenant DB migrated to
`0261_merge_budget_evaluation`) on the live stack and reran the matrix as the owner with a `max_cost_usd` of 3.00,
run `eval_444f64fceabc420d8df77b46`: 3 questions × 6 candidates including `openai/gpt-5.4-mini` at two reasoning
settings (now allowed), Anthropic, xAI, Gemini and OpenRouter (`deepseek-v4-flash`).

| Result | Evidence |
|---|---|
| 18/18 candidate slots completed and judged; no `unknown`, no pre-dispatch refusal | run response |
| OpenRouter settled from the provider receipt (6 usage events, `charge_source=provider_receipt`, $0.0076); xAI likewise; Gemini, Anthropic, OpenAI from rate cards | `llm_usage_events` |
| Run total $0.6025 available, from the usage ledger; `run_budget` cap 3.00 / settled 0.6025 / held 0 / remaining 2.3975 | report |
| Preflight before dispatch: 18 candidate + 18 judge slots, shared cap $10,000 with settled/held/remaining | `POST /runs/preflight` |
| Judge input is the new layout with the "reasonable" instruction | judge conversation |
| Drawer shows the mocked `load_wiki` call labelled "Mocked by environment" next to the live calculator (SPA #3379) | `composite-drawer-mocked-tool.png` |
| Q1 and Q2: 12/12 pass across all six candidates | report |
| Q3 (mocked load_wiki + calculator): 1/6 pass | see below |

**Q3 finding.** Five models called `load_wiki` with `query: "."`/`cursor: "."` instead of null; the `demo`
environment is a format-1 fixture with exact arguments, so the mock refused with "did not match the ordered
interaction", the models retried the same call and gave up, and the judge correctly failed them. The real tool would
also have rejected a non-null cursor on `read`, but with a specific validation error the model could act on. Fix in
progress (branch `codex/evals-mock-optional-arguments`): validate arguments with the real tool's rules before the
mock lookup, treat null fixture arguments as "not supplied", and move `demo` to format 2 matching on action and path.

**Remaining limitation.** `openrouter/meta-llama/llama-4-maverick` and other OpenRouter models without a published
price are no longer listed or enableable under the single pricing rule (26 OpenRouter models listed, 25 available);
that is the honest outcome of "no price, no dispatch", not a defect.

## 2026-09-27/28: 24-question, 15-candidate matrix

**Stack under test.** Same live stack and owner sign-in as above, serving the core composite branch
`codex/evals-acceptance-composite-20260927` (merges in order visible with `git log --first-parent`), with the SDK, UI
and SPA composites `codex/evals-sdk-composite-20260927`, `codex/evals-ui-composite-20260927` and
`codex/evals-spa-composite-20260927` mounted by the SPA on `:8080`. Judge: `openai/gpt-5.4-mini` at effort low
(#1617). The composite branch has no PR of its own; draft PR #1620 is the composite PR for the 2026-09-26 build.
Scratch evidence (analysis dumps, run and report JSON, screenshots) is in the session scratchpad
`/private/tmp/claude-501/-Users-justinswansburg/a7980255-ebb8-41ed-993d-1cffc749d42d/scratchpad/`; file names below
are relative to it.

**Question set.** `question_set_45aef746348444ef9ad5cb5a`: 24 single-turn questions taken from the Syncly
extension's packaged `core_100`, all bound to the `core` eval environment (listed with their expected answers in
`matrix24_questions.json`). They cover a greeting, an ambiguous "tell me about the deal", CRM lookups, writes (add
contact, create task, draft email), meetings, emails, Slack, research tools, the wiki and a calculation.

### Runs

| Run | When (UTC) | Shape | Outcome | Spend |
|---|---|---|---|---|
| `eval_c1f8b42b467d42a9a3d4e46d` (warm-up) | 09-28 02:34–02:55 | 24 × 4: gpt-5.4-mini low, claude-haiku-4.5 low, gemini-3.5-flash low, deepseek-v4-flash (omitted) | 96 slots: 86 completed, 6 failed (`internal_error`, turn exhaustion), 4 unknown (`provider_timeout`, the old 120 s harness limit). Judge passed 66/86. Report cost/latency/tokens `incomplete` for three of four candidates because of the unknowns. | $5.32325688 settled, $0.165216 held (cap $12) |
| `eval_a473055fd8b84555b451f3d3` (sanity) | 09-28 ~03:40, after the #1626/#1629/#1630 merges | short check run on the composite | Its artifact-marker failures (`conv_159d44c84413` Haiku, `conv_96f336c5c95f` DeepSeek) drove #1631. | – |
| `eval_4c7f3c5e2ddb484e8b709961` (matrix, first attempt) | 09-28 03:43–04:14 | 24 × 15 (below) | **Cancelled** after 31 min at 116/360 dispatched: 109 completed, 4 failed, 3 `unknown` (`request_cancelled`), 244 `not_run`. Cause: worker head-of-line blocking (below). | $9.573 settled per-attempt; run budget at cancel $9.61667299 settled + $0.160815 held |
| `eval_fcc6bafd7e224ed3bb6bce71` (matrix) | 09-28 04:15:21–04:39:29 | 24 × 15, window 8 | **360/360 finished in 24 min: 343 completed and judged, 17 failed, 0 unknown.** Every report metric `available` (720/720 candidate+judge attempts covered). | **$23.982318 exact** from the usage ledger: $23.010 candidates + $0.972 judges (360 calls); run budget $60 cap / $23.98232076 settled / $0 held / $36.01767924 remaining |

The 15 candidates (`matrix_candidates.json`) include seven same-model pairs at different reasoning settings, which
the chart encodes by marker shape. The matrix was served from the composite through #1632 (the sliding-window
worker); #1633–#1636 were written from this run's evidence afterwards.

### Matrix results per candidate (`matrix_report.json`)

"Pass / judged" is `passed_attempts` / `scored_attempts`; "judge fail" = judged minus passed; "failed" = candidate
executions that ended `failed` (not judged). Cost is the mean settled USD per candidate execution (judge excluded);
latency is the mean per completed attempt; tokens are the mean per candidate execution. All values `available`.

| Candidate | Reasoning | Pass / judged | Judge fail | Failed | Cost / attempt | Latency | Tokens / attempt |
|---|---|---:|---:|---:|---:|---:|---:|
| `openai/gpt-5.4-mini` | low | 19/22 | 3 | 2 | $0.0160 | 12.7 s | 106,020 |
| `openai/gpt-5.4-mini` | high | 19/22 | 3 | 2 | $0.0237 | 28.7 s | 125,068 |
| `openai/gpt-5.4` | medium | 19/23 | 4 | 1 | $0.0762 | 33.2 s | 116,439 |
| `anthropic/claude-haiku-4-5-20251001` | low | 20/24 | 4 | 0 | $0.0225 | 10.1 s | 102,216 |
| `anthropic/claude-haiku-4-5-20251001` | high | 20/24 | 4 | 0 | $0.0222 | 10.6 s | 105,901 |
| `anthropic/claude-sonnet-4-6` | medium | 22/24 | 2 | 0 | $0.0763 | 15.7 s | 116,575 |
| `gemini/gemini-3.5-flash` | low | 22/22 | 0 | 2 | $0.1556 | 30.5 s | 229,995 |
| `gemini/gemini-3.5-flash` | high | 18/18 | 0 | 6 | $0.2616 | 29.0 s | 335,311 |
| `gemini/gemini-3.1-flash-lite` | medium | 20/22 | 2 | 2 | $0.0107 | 7.6 s | 133,699 |
| `openrouter/deepseek/deepseek-v4-flash` | high | 21/24 | 3 | 0 | $0.0054 | 46.9 s | 192,075 |
| `openrouter/deepseek/deepseek-v4-flash` | xhigh | 21/22 | 1 | 2 | $0.0040 | 31.7 s | 159,971 |
| `openrouter/moonshotai/kimi-k3` | low | 20/24 | 4 | 0 | $0.0684 | 16.3 s | 107,558 |
| `openrouter/moonshotai/kimi-k3` | high | 19/24 | 5 | 0 | $0.0706 | 20.1 s | 109,815 |
| `openrouter/z-ai/glm-5.2` | high | 22/24 | 2 | 0 | $0.0775 | 17.6 s | 134,726 |
| `openrouter/qwen/qwen3.7-max` | reasoning on (`enabled`) | 22/24 | 2 | 0 | $0.0682 | 22.3 s | 125,886 |
| **Total** | | **304/343** | **39** | **17** | | | |

The 17 failures: Gemini 3.5 Flash 8 (main agent at its 10-turn cap), Gemini 3.1 Flash Lite 2 (turn budget), the three
OpenAI candidates 5 (the wiki questions q19/q20, `load_wiki` placeholder loops, root-caused in #1633), DeepSeek xhigh 2
(one turn budget, one `model_output_contract`: an artifact reference that did not match, after #1631's single repair
turn). Five questions passed on all 15 candidates: the three-bullet summary, opportunity stage values, emails from
Adams Group, the ROI calculation and the user id for Alex Morgan. Accuracy is conditional on judged attempts; the Gemini 3.5 Flash
"100 %" lanes excluded 2 and 6 failed executions, which the report shows as `scoring_coverage` 22/24 and 18/24.

Screenshots: `m360b-results.png` (Results for the matrix: run-cap line, provider/reasoning legend with on / low /
medium / high / xhigh shapes, three charts with all 15 candidates plotted and their "N/24 judged" lists) and
`m360b-results-expanded.png` (Question results with the Judged column, e.g. q19 "11/15 passed · 1 failed · 3 not
judged"; Attempts with filters, "Showing 360 of 360 attempts", per-attempt cost/time, a Details row with tokens,
LLM/tool calls, local start/end time, and the judge history with the verdict reason). `t-results-1440.png` and
`u-results-1440.png` are the SPA harness before/after #3387 (fixture data, not a paid run): one row per candidate
attempt with three judge attempts in its history, an unsettled attempt shown "Incomplete · held $0.00225001", and
the `evaluation_timeout` label "Evaluation time limit".

### Defects found and what changed

Core (`esconsulting-io/agentflow`; bases as listed on each PR):

| PR | Defect (evidence) | Change |
|---|---|---|
| #1623 (+ SDK #138) | Results had no per-attempt cost/time. | Every candidate and judge attempt in the run detail carries `metrics`: ledger `cost` (`incomplete` while anything is unsettled, `available` 0 only when nothing was charged), `held_usd`, `execution_time`, `tokens`, `llm_calls`, `tool_calls`, `started_at`/`completed_at`; one SQL statement per run detail. |
| #1624 / #1625 | Every curated OpenRouter route was declared `reasoning.state = "unsupported"`, so DeepSeek V4, GLM 5.2, Kimi K3, Qwen 3.7 Max could not be compared at reasoning settings; Qwen3 235B thinking overclaimed "off" (real call returns 400). Usage rows recorded `reasoning_effort=None` for OpenRouter. | Static catalog declares exactly what OpenRouter publishes; one `_sent_reasoning_effort` reads either carrier. #1625 proves it with 8 recorded paid OpenRouter responses whose receipts settle exactly. |
| #1626 | Environment `acc-*` keys rejected by tools whose `account_id` is the UUID `AccountId` pattern (16 + 2 failures in the warm-up; Gemini looped). Harness timeout of 120 s recorded as `provider_timeout`. | Keys rewritten to the eval UUID only when the declared `pattern` rejects the key and accepts the UUID (hand-kept tool list deleted). `AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS` default 600; harness expiry is `unknown` with category `evaluation_timeout`, hold kept. |
| #1627 | OpenRouter admission holds used drifted catalog prices (DeepSeek V4 Flash 2.39x too small, GLM 5.2 1.49x too large, missing long-context tiers; Nemotron free route delisted). | Prices are the exact decimal shift of OpenRouter's published per-token prices, with long-context tiers; contract test against the dated fixture; migration `0249` removes Nemotron from defaults and tenant selections. Stacked on #1624. |
| #1628 (+ SDK #139, UI #216) | In the warm-up, one or two `unknown` attempts made a candidate's cost, latency and tokens `null`, hiding 22 of 24 settled charges; charts plotted one candidate. | New metric status `partial` with required `covered_attempts`/`total_attempts`: exact value over covered attempts only, reason counts uncovered attempts by cause; `incomplete` now means nothing covered executed. One `_attempt_measures_select` classifies every attempt. UI plots partial candidates with a dashed marker and lists unplottable ones with their reason. |
| #1629 | Judge read the expected answer as a checklist (greeting failed for not listing help areas; ids, timestamps, meeting ids demanded); `draft_email` artifact content never reached the judge; ownership and relative dates judged against the run owner and today, not the eval persona and reference time. | Expected answer is a reference for substance; details are required only when marked ("must include", "required", "exactly", "return the id"). Artifact events appended to the curated trace; Context carries `eval_user` and `eval_reference_datetime`. Measured on the warm-up's 86 judged attempts: **79/86 pass with the new instruction vs 60/86 for the live-API control reruns**, 8/8 negative controls still failed; judge effort kept low. Paid spend for the measurement ≈ $2.19. |
| #1630 | `core` let unmocked tools run live against the tenant (`get_mention_context`, `read_conversation`, `SnowflakeAgent`, `update_contact_account`, …); `search_records` with `objects` raised argument mismatches (10 failures); several tools had no interactions. | `live_tools` allowlist in `ENVIRONMENT.json` (core: 30 entries, misdirection: 16); every other unmocked call or delegation is refused as a failed tool result `EVAL_ENVIRONMENT_TOOL_UNAVAILABLE` naming related mocked tools. `"no_match": "empty"` for search/list tools only. Question-set API returns `live_tools`. Core data regenerated with the missing interactions. `demo` (no allowlist) unchanged. |
| #1631 | Paid sanity run `eval_a473055fd8b84555b451f3d3`: a malformed or nonexistent artifact marker raised `ArtifactPresentationContractError` mid-stream and failed the whole run as `internal_error`. | One bounded repair turn (discarded reply superseded and dropped from the result); a second violation fails with `error_category: model_output_contract`, `retryable: false`. Base `main`. |
| #1632 | First matrix `eval_4c7f3c5e2ddb484e8b709961`: the worker claimed a page of N and waited for all of them, so one slow attempt idled the others (1 running / 276 pending; ~6 → ~1 attempt/min). | Sliding window: keeps `EVALUATION_CANDIDATE_CONCURRENCY_LIMIT` items in flight and claims the next as each finishes; each item saves on completion; cancellation checked before every refill. Default window 4 → 8 (provider concurrency still capped by `LLM_CONCURRENCY_LIMIT` 30 and every call still budget-admitted). |
| #1633 | Matrix: gpt-5.4-mini low/high and gpt-5.4 spent all 10 turns calling `load_wiki` with `query: "/"`, `cursor: "/"`. `llm_request_snapshots` show OpenAI received `anyOf: [{"type": "string", "nullable": true}]`: LiteLLM's Gemini adapter rewrote the shared cached tool schemas in place, so after one Gemini call in the process every OpenAI request forbade null (348 corrupted requests vs 56 as emitted over 3 days). | Each `litellm.acompletion` attempt gets its own deep copy of `tools` (~0.9 ms for 86 tools). Base `main`. |
| #1634 | Three `UntranslatableCharacterError` failures writing tool requests containing NUL (two degenerate gpt-5.4 sub-agent inputs, one `cursor = "\u0000"`); the request and response rows were silently lost from the trace. | One sanitiser replaces NUL with U+FFFD at the `ConversationPart`/`ArtifactInstance` mapper listeners and the outbox enqueue, logging `database.nul_characters_replaced`. Base `main`; the composite also sanitises evaluation attempt rows. |
| #1635 | Judge trace for a delegated conversation had two `final_response` events and attributed sub-agent tool calls to the root agent. | Flat events with an `agent` field; `sub_agent_request`/`sub_agent_response` events (with sub-agent `cost_usd`); exactly one `final_response` (the root agent's). Found, not fixed: part ids derived from provider tool-call ids collide across conversations (Kimi), and the insert failure silently loses delegation rows. |
| #1636 | `get_record` failed for 4 of 5 opportunities (every `record_id` resolved as an account); `get_record_fields` answered the accounts catalog for every type; the environment handed out `acc-*` keys the account tools' UUID contract rejects, so 40 of 360 conversations spent turns hunting for "the canonical UUID" (4 of Gemini 3.5 Flash's 8 turn-cap failures). | `record_id` resolves against its `object_type`; per-type `get_record_fields`; every account id in core results is the canonical UUID. Stacked on the composite; open. |

SPA (`SynclyUS/snc-spa`): #3386 one Attempts row per candidate attempt with judge history, readable questions,
per-attempt metrics (unknown/unsettled shows "Incomplete", never $0.00); #3387 Attempts filters in the URL, "Judged"
column in Question results, one local-time formatter (UTC offset on hover), labels for `evaluation_timeout` and
`model_output_contract`, `partial` metrics rendered as "value · N of M settled"; #3388 drawer labels each tool call
"Mocked by environment", "Live" or "Not available in environment" from `mocked_tools`/`live_tools`.

### What to verify

1. On the composite (or once the PRs land), rerun the 24-question set with a subset of candidates and compare against
   the table above: Gemini 3.5 Flash turn-cap failures should drop (#1636), the OpenAI wiki failures should be gone
   (#1633), and no `internal_error` should come from artifact markers (#1631).
2. `GET /api/v1/evals/runs/eval_fcc6bafd7e224ed3bb6bce71/report`: `total_cost` 23.982318237052 `available`,
   `covered_attempts` = `total_attempts` = 720; per-candidate values as tabled.
3. Sum of per-attempt `metrics.cost` over candidate and judge attempts equals the report's run total
   ($23.010034 + $0.972285 = $23.982318); the run budget shows $23.98232076 settled and $0 held.
4. In the drawer of a `core` conversation, a refused call (for example `search_transcripts`) is labelled "Not
   available in environment" and appears in the judge trace as a failed tool result.
5. Judge drawer for a delegated conversation (e.g. `conv_e01650bacfe5`): one final response, delegation events.

### Open items for the reviewer

- **Expected-answer authoring in `core_100`.** The greeting question's expected answer lists help areas ("offers help
  with CRM, emails, meetings, tasks, or research"); even with #1629 the judge failed 4 of 15 matrix greetings for not
  naming them. Several references still name ids and timestamps (`acc-…`, `C001`, the wiki page's updated time). Fix
  the references in the extension rather than the judge.
- **Extension follow-ups** (from #1636): `get_record_fields.field_names` is required-and-nullable with no default
  (`records_tools.py:844`), recommend `= None`; `get_transcript_summary` exposes configured-mode `llm_config` to the
  model (`meetings_tools.py:1882`) and needs an `AppliesWhen` restriction.
- **Gemini 3.5 Flash turn exhaustion** (8 of 48 attempts at the main agent's 10-turn cap); two (`conv_cf42ccffe78d`,
  `conv_4bb91f7a7761`) hit environment gaps not fixed yet.
- **`core` environment gaps:** `search_records` ignores `objects`; the default `emails`/`email_threads` answer returns
  the same email for any query; `get_opportunity_activity_timeline` is not mocked; `create_task` matches phrases from
  the whole argument text (`EVAL_ENVIRONMENT_AMBIGUOUS_MATCH` ×7 in `conv_4d4c1d05ea65`); `misdirection` still hands
  out account keys.
- **SDK release ordering.** Core with #1628 returns `status: "partial"` and the new required counts; an SDK older than
  the #139 build rejects the report (`status must be one of: available, incomplete, unavailable`). Release the SDK
  and bump the UI/SPA pins before deploying core. UI #216's own CI needs that published SDK.
- **Prompt blocks in eval mode** still query live GraphQL while building the candidate's prompt. `live_tools` is
  enforced in the tool executor, so it does not stop them.
- **Delegation-row loss** (#1635 finding): conversation-part ids derived from provider tool-call ids collide across
  conversations and the failed insert is swallowed.

## 2026-09-28: turn limit, reference alignment, fourth matrix

Same live stack, owner sign-in, judge (`openai/gpt-5.4-mini` at effort low) and scratchpad as the previous section.
Two more 24 × 15 matrices ran with the same 15 candidates (`matrix_candidates.json`):

| Run | When (UTC) | Question set | Outcome | Spend |
|---|---|---|---|---|
| `eval_f13c5bea50c347a99b93ad39` (third matrix, `matrix3_*`) | 09-28 05:10–05:28 | `question_set_45aef746348444ef9ad5cb5a` (the 24 questions above) | 360/360 finished: 355 completed and judged, 5 failed (Gemini 3.5 Flash high ×4, Gemini 3.1 Flash Lite ×1, all at the 10-turn cap), 0 unknown. Judge passed 319/355; 330/355 after the #1637 re-judge below. | $17.2055897916484 `available` (720/720 covered); run budget $60 cap / $17.20559195 settled / $0 held |
| `eval_6ec6f26907434a7a8eb13637` (fourth matrix, `matrix_*`) | 09-28 14:44–15:11 | `question_set_1fce8632eba647edb099a905` (the same 24 questions from the aligned `core_100`, below) at a 20-turn default | 360/360 finished: 355 completed and judged, 4 failed, 1 unknown. **Judge passed 333/355.** | $19.800983825086 `partial` (719/720 covered, one unknown hold); run budget $60 cap / $20.90287444 settled / $0.165297 held / $38.93182856 remaining |

### Default turn budget 10 → 20

Justin raised the default after seeing Gemini 3.5 Flash exhaust 10 turns (8 of 48 attempts in the second matrix, 4 of 48
in the third, plus one Gemini 3.1 Flash Lite). Core PR #1638 (base `main`, open) sets `DEFAULT_MAX_TURNS = 20` and makes
the hardcoded 10s (tenant bootstrap, agent-catalog upsert, ORM column default, `SubAgentService`) read it. Migration
`0249_default_max_turns_20` moves rows at the old default to 20 and sets the column default to 20; any other explicit
value is untouched. Tenant bootstrap re-applies the code default to system agents at every boot. #1639 (merged into the
composite) brings the same change to `codex/evals-acceptance-composite-20260927`, where `0249` is reparented under the
`0263_merge_budget_evaluation` merge. A database already stamped at `0263` counts `0249` as applied, so a plain `alembic
upgrade head` does nothing there. Re-stamp it at the four real parents first (commands in #1639).

**Rerun at 20 turns.** The 5 turn-exhausted attempts of the third matrix were rerun at 20 turns:

| Question (candidate) | Result at 20 turns |
|---|---|
| "Look up the Acme Corp account" (Gemini 3.5 Flash high) | Passed: 10 model calls, $0.14 |
| "Tell me about the deal." (Gemini 3.5 Flash high) | Turn budget exhausted again: 60 model calls, 96 tool calls, $2.52 |
| Draft the Q2 review email (Gemini 3.5 Flash high) | Turn budget exhausted: 73 model calls, 95 tool calls, $1.44 |
| "What is the status of the Henderson deal?" (Gemini 3.5 Flash high) | Hit the 600 s harness limit (`unknown`): 77 model calls, $0.18 held |
| Latest meeting on July 15 (Gemini 3.1 Flash Lite medium) | Completed, judged fail |

A turn count does not bound spend: delegation gives every sub-agent its own budget, so one attempt can make 60+ model
calls. The fourth matrix shows the same thing: its two turn-exhausted Gemini 3.5 Flash attempts cost $1.0311237
(q1, 52 model calls) and $1.6276377 (q13, 107 model calls). Only the run cap and the monthly caps bound such an
attempt. A per-attempt spend cap is proposed, not built.

### Judge alias table (#1637)

#1636 made the `core` environment hand out canonical account UUIDs, but expected answers name the environment keys
(`acc-adams-001`), so the third matrix's judge failed correct answers for "wrong account ID". #1637 (merged into the
composite) adds `entity_aliases` to the judge context: every seeded account, contact and opportunity key mapped to its
UUID, derived from the environment's initial state (`null` without an environment), plus one instruction sentence
saying key and UUID denote the same record. Re-judging the 14 identifier-related fails of the third matrix flipped 11
to pass. The other 3 are real errors: a fabricated contact id that no tool returned, an invented "renewal in 2 days",
and an unsupported "5 open opportunities".

### Reference alignment (core #1640, extension #143)

Justin: "update the question or the expected answer — this shouldn't be a change to the judge". Core #1640 (merged into
the composite) rewrites the generators `scripts/eval/generate_core_100.py` and `scripts/eval/generate_misdirection.py`
and edits `memory_archival_recall.json` by hand, so every expected answer describes the substance a correct reply must
contain and says "must" for required content and every write. Counts: `core_100` 91 of 95 standalone references plus all
10 multi-turn turns (unchanged: the three guardrail checks and "Find the user ID for Alex Morgan"); `misdirection_15`
all 16 turns; the memory reference now requires `recall_memory`. No judge, environment, scenario id or
`reference_tool_calls` change. Two questions were reworded because the environment could not answer them as asked: "next
Friday" → "Friday next week" (`core_tasks_update_01`) and "the most recent daily standup" → "the Daily Standup meeting
notes" (`core_route_slack_update_01`). SynclyUS/agentflow-extensions#143 ships the regenerated files (stacked on #138,
open) with the full old → new table in its body.

Flagged there, not changed:
- `core_utility_calculator_01`: the `calculator` mock matches one expression shape (containing `50000`); any other
  form gets the default "15% of 240 = 36", so an honest calculator user can report a wrong ROI.
- `core_wiki_list_01`: listing `projects/` returns `q3-planning.md`, which is not seeded.
- `core_records_create_contact_01`: the `create_record` result lacks the Acme account link.
- `core_emails_cached_handoff_01`: a sub-agent delegation-contract check, not a user question; remove it from the set.
- `core_records_delete_record_01`: depends on eval runs auto-approving the delete; confirm or no candidate can pass.

### Fourth matrix results per candidate (`matrix_report.json`, third matrix from `matrix3_report.json`)

Columns as in the previous section's table. The third-matrix column is the original verdict, before the re-judge.

| Candidate | Reasoning | Pass / judged | Judge fail | Failed | Cost / attempt | Latency | Tokens / attempt | 3rd: pass / judged | 3rd: cost / attempt |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `openai/gpt-5.4-mini` | low | 21/24 | 3 | 0 | $0.0111 | 15.3 s | 72,557 | 22/24 | $0.0095 |
| `openai/gpt-5.4-mini` | high | 22/24 | 2 | 0 | $0.0128 | 22.0 s | 81,226 | 22/24 | $0.0125 |
| `openai/gpt-5.4` | medium | 24/24 | 0 | 0 | $0.0489 | 22.8 s | 75,131 | 22/24 | $0.0452 |
| `anthropic/claude-haiku-4-5-20251001` | low | 20/24 | 4 | 0 | $0.0259 | 13.6 s | 100,459 | 19/24 | $0.0183 |
| `anthropic/claude-haiku-4-5-20251001` | high | 21/23 | 2 | 1 | $0.0208 | 14.1 s | 100,219 | 21/24 | $0.0210 |
| `anthropic/claude-sonnet-4-6` | medium | 22/24 | 2 | 0 | $0.0747 | 19.8 s | 107,334 | 20/24 | $0.0669 |
| `gemini/gemini-3.5-flash` | low | 24/24 | 0 | 0 | $0.1292 | 45.6 s | 200,766 | 22/24 | $0.1053 |
| `gemini/gemini-3.5-flash` | high | 21/21 | 0 | 2 (+1 unknown) | $0.1884 partial (23/24) | 36.6 s partial | 304,994 partial | 19/20 | $0.1621 |
| `gemini/gemini-3.1-flash-lite` | medium | 21/24 | 3 | 0 | $0.0178 | 21.4 s | 193,393 | 19/23 | $0.0092 |
| `openrouter/deepseek/deepseek-v4-flash` | high | 24/24 | 0 | 0 | $0.0042 | 45.5 s | 168,584 | 21/24 | $0.0037 |
| `openrouter/deepseek/deepseek-v4-flash` | xhigh | 22/23 | 1 | 1 | $0.0043 | 51.4 s | 163,022 | 22/24 | $0.0046 |
| `openrouter/moonshotai/kimi-k3` | low | 21/24 | 3 | 0 | $0.0711 | 38.0 s | 92,923 | 23/24 | $0.0669 |
| `openrouter/moonshotai/kimi-k3` | high | 24/24 | 0 | 0 | $0.0795 | 29.0 s | 96,503 | 23/24 | $0.0557 |
| `openrouter/z-ai/glm-5.2` | high | 24/24 | 0 | 0 | $0.0316 | 21.7 s | 119,559 | 22/24 | $0.0327 |
| `openrouter/qwen/qwen3.7-max` | reasoning on (`enabled`) | 22/24 | 2 | 0 | $0.0630 | 25.1 s | 105,510 | 22/24 | $0.0621 |
| **Total** | | **333/355** | **22** | **4 (+1 unknown)** | | | | **319/355** | |

The 5 non-completed attempts: Gemini 3.5 Flash high turn exhaustion ×2 (q1 "Tell me about the deal", q13 the email
draft; q13's error reads "Maximum conversation turns (20) reached"); `model_output_contract` after #1631's repair turn
×2 (Haiku high q11, DeepSeek xhigh q13: an artifact reference that did not match); and one `unknown` /
`evaluation_timeout` (Gemini 3.5 Flash high q5 Henderson, 83 model calls and 101 tool calls before the 600 s limit,
$0.165297 held). Thirteen questions pass on all 15 candidates, against 10 in the third matrix and 5 in the second: the
greeting, the three-bullet summary, Sarah Chen, list accounts, the Adams Group health score, the nonexistent account,
stage values, the Globex meeting notes, Tesla SEC filings, the `projects/` wiki list, Slack channels, the ROI
calculation and Alex Morgan's user id. The remaining 22 judge fails are spread across the ambiguous deal question (2),
the Adams Group churn question (4), Adams Group emails (3), the Alex Morgan follow-up task (3), Nvidia news (4) and
single fails elsewhere (`matrix_analysis.txt` lists each with the judge's reason).

The run budget's settled $20.90287444 is $1.101891 more than the report total, which covers only the 719 settled
attempts. That gap is consistent with the timed-out attempt's 83 calls having settled one by one while the attempt
itself stays `unknown`; it has not been checked against `llm_usage_events`.

**Total paid spend** for the whole acceptance effort (every run in this record plus the judge measurements) is about
$80.

### What to verify (additions)

1. On the composite, `agents.max_turns` is 20 for rows that were at 10 and unchanged for other values; a fresh
   tenant's system agents seed 20. On a DB already at `0263`, re-stamp as in #1639 before `upgrade head`.
2. Judge drawer Context for a `core` question shows `entity_aliases` (for example `acc-adams-001` → `b9413571-…`);
   for a question without an environment it is `null`.
3. `GET /api/v1/evals/runs/eval_6ec6f26907434a7a8eb13637/report`: `total_cost` 19.800983825086 `partial`,
   `covered_attempts` 719 of 720; Gemini 3.5 Flash high shows `partial` cost, latency and tokens (23 of 24) and the
   others `available`, with values as tabled.
4. The packaged `core_100` in extension #143 is byte-identical to core's regenerated
   `eval_datasets/local/core_100.json`.

### Open items (additions)

- **Per-attempt spend cap.** Proposed, not built. Until then a single turn-exhausting attempt can spend $1–2.50 and
  only the run and monthly caps bound it.
- **Environment defects** flagged in #143: calculator expression matching, the unseeded `q3-planning.md`, the
  `create_record` account link, `core_emails_cached_handoff_01` removal, delete-record auto-approval.
- **Merge order:** #1638 on `main` carries `0249` with a different `down_revision` than the composite's copy (same
  revision id); ext #143 must be retargeted to `main` after #138 merges.
