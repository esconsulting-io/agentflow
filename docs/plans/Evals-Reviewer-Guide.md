> **Historical archive — snapshot 2026-09-28.** Retained from [Core #1589](https://github.com/esconsulting-io/agentflow/pull/1589) at `b1f0101b8b4490c126d9667f562922bd261c88d3`.
> The original text below is dated evidence, not current instructions or release verification. Its commands, links, results and open-status statements describe that snapshot; restoring it does not rerun or authorize any campaign.
> [Historical record index](README.md#historical-validation-records).

# AgentFlow Evals: reviewer guide (2026-09-28)

**What it is.** Pick one AgentFlow agent, one or more model candidates (the same model at different reasoning
settings is allowed), and one or more question sets; each question runs against each candidate through the ordinary
chat path; a private judge agent grades every answer against the expected answer using a curated trace; Results shows
attempts, judge verdicts, three within-run charts (accuracy vs cost, latency, tokens) and run totals from the usage
ledger. Environment-bound question sets mock exactly the tools they name. An environment that declares `live_tools`
(the packaged `core` and `misdirection` do) lets only those unmocked tools and sub-agents run live and refuses every
other call as a failed tool result `EVAL_ENVIRONMENT_TOOL_UNAVAILABLE`; one without it (`demo`) runs every unmocked
tool live with the caller's ordinary permissions. Runs are owner-scoped; candidate and judge conversations are owned by the evaluations service
principal and are reachable only from Results.

**Where.** Agent Lab → Evaluations (`/agent/lab/evals`): Datasets (packaged Syncly sets plus your own), Runs (form
with model rows, reasoning per row, optional max cost, preflight showing slots and budget headroom), Results (charts
with provider/reasoning legend, question totals with a Judged column, attempts with one row per candidate attempt,
candidate/judge status and error category, per-attempt cost, time, tokens and call counts, the full judge history,
filters kept in the URL, and a row menu for candidate/judge conversations and reruns).

**Try this (five minutes, a few cents).** 1) Datasets → New set: one question with an expected answer, environment
"No environment". 2) Runs: agent "AI Agent", models GPT-5.4 mini plus the same model at effort low, select your set
and "Demo smoke test", optionally max cost 0.50; check the preflight panel shows 4 candidate + 4 judge slots and the
budget headroom; Run. 3) Watch statuses; open Results; open a candidate drawer (the demo set's `load_wiki` call is
labelled "Mocked by environment"; in a `core` set, calls are labelled "Live" or "Not available in environment"); open
the judge drawer (instruction block, Context with the eval user, reference time and `entity_aliases` key-to-UUID
table for environment questions, Question, Expected answer, Candidate final answer, Candidate trace with artifacts
and `agent`-attributed delegation events). 4) Row menu → Rerun attempt; attempt 2 appears as its own row, attempt 1
unchanged. 5) Filter Attempts by model, status or verdict, reload, and check the filter survives.

**Writing expected answers.** Write the expected answer as the content a correct reply must contain (the facts, items
or number), not the layout you want; the judge ignores formatting, labels, list-versus-inline layout, separators and
the order of independent items. The expected answer is a reference for substance, not a checklist: ids, timestamps
and exact field values the question did not ask for are not required unless the expected answer marks them ("must
include", "required", "exactly", "return the id"), and examples joined by "or" are only examples. Artifacts the
candidate created count as its output, and ownership and relative dates are judged against the environment's eval
user and reference time. When a specific tool, procedure, order or output format is itself required, say so
explicitly in the question or the expected answer (for example "must use the calculator tool" or "reply as one
semicolon-separated line"), because the judge enforces only what is stated. The judge context maps every seeded
record's environment key to the UUID the environment hands out (`entity_aliases`, #1637), so a reference may name
either. The packaged `core_100`, `misdirection_15` and memory sets are written this way (core #1640, extension #143);
when a reference and a correct answer disagree, fix the question or the reference, not the judge.

**Budgets.** Every provider call is reserved against the monthly user and funder caps and, when set, the run cap,
before dispatch; settlement replaces the hold with the exact charge at once; a call whose charge cannot be
established stays `unknown` with its hold (expiring after a bounded window) and is never shown as $0; pre-dispatch
refusals are known $0.00. Costs below one cent are shown exactly. A report metric is `partial` when some attempts
have no known measure: its value covers only the settled/measured attempts and it shows "N of M" coverage (dashed
marker in the charts); `incomplete` means nothing covered has executed. An attempt that exceeds the harness limit
(`AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS`, default 600) is `unknown` / `evaluation_timeout` with its hold kept; an
artifact-marker violation that survives one repair turn is `failed` / `model_output_contract`. Agents default to 20
tool-calling turns (#1638, composite #1639), and every sub-agent gets its own budget, so turns do not bound spend:
single turn-exhausting attempts cost $1.03–$2.52 in the paid matrices. There is no per-attempt spend cap yet; set a
run max cost.

**Throughput.** The worker keeps `EVALUATION_CANDIDATE_CONCURRENCY_LIMIT` (default 8) attempts in flight and claims
the next as each finishes, so one slow attempt no longer stalls the run; the 360-attempt matrix finished in 24 min.

**Deploy order.** Core with the `partial` metric status requires an SDK at or after the #139 build: release the SDK
and bump the UI and SPA pins before core deploys, or older clients reject the report. Migration
`0249_default_max_turns_20` moves agents at 10 turns to 20; on the composite, a database already stamped at
`0263_merge_budget_evaluation` must be re-stamped at its four real parents before `upgrade head` (commands in #1639),
otherwise nothing runs and agents stay at 10.

**Known limitations.** Models the tenant has not enabled, or that have no published price, cannot be selected;
multi-turn scenarios in packaged sets are excluded (count shown on the set); mocks match exact non-null arguments
(fix in progress for optional arguments); no cross-run history chart; no reviewer/admin permission model beyond
run ownership; tool display metadata is bypassed only inside eval drawers; drawer mock/live labels use the
environment's current tool lists, not a per-run snapshot; prompt blocks can still read live data while an eval
prompt is built; no per-attempt spend cap; `core` has known gaps (`search_records` ignores `objects`, `create_task`
phrase matching, the calculator mock matches one expression shape, `projects/q3-planning.md` is listed but not seeded,
the `create_record` result lacks the account link, delete-record depends on approval being auto-resolved); see the
2026-09-27/28 and 2026-09-28 sections of the acceptance record.

**Evidence.** [Paid acceptance record](Evals-Paid-Acceptance-2026-09-26.md), the load and multi-tenant
verification in `Budget-Accounting-Load-Verification.md`, the pricing audit in
`Pricing-Cost-Budget-Audit-2026-09-26.md`, and the browser E2E suite in snc-spa `e2e/evals/`.
