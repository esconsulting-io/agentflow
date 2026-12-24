# Product evaluation CLI and regression receipts

`python -m scripts.eval.product` uses the authenticated in-app evaluation API. It has no independent judge, rubric, replay engine or TSV format. The dashboard runner uses this same product lifecycle. The former standalone replay and five-dimension judge commands are retired.

## Authenticated rollout checks

With the matching `@useagentflow/cli` on PATH, sign in once per deployment using its **app URL**. For example, these profiles select Syncly dev-next and the syncly workspace in Honeycomb dev.

```bash
agentflow login https://syncly.next.syncly-dev.net --profile syncly-dev
agentflow login https://web-dev.useagentflow.co --profile honeycomb-dev --tenant syncly
```

The CLI discovers the API endpoint, handles browser sign-in, and refreshes the saved profile. Python passes request JSON over stdin. Profile selection takes precedence over environment settings. A failed profile never retries with an unrelated token. Do not copy personal credentials into CI.

After a rollout, run these checks with the target's profile and a reviewed run request using that deployment's own question set, candidates, judge and spending cap.

```bash
python -m scripts.eval.product --profile "$PROFILE" access
python -m scripts.eval.product --profile "$PROFILE" smoke --request-file "$REQUEST"
```

Both checks are read-only. Check the returned endpoint and tenant. Syncly derives its tenant from the identity and can report a null tenant. The smoke check calls preflight and requires candidate and judge slots, available budget, a positive cap and no pending tool approvals. It cannot verify worker or provider health.

For end-to-end verification, use the ID of a newly completed, explicitly authorized run from that rollout. Check that the saved questions retain the intended environment and tool effects policy before starting paid work.

```bash
python -m scripts.eval.product --profile "$PROFILE" verify-run --run-id "$RUN_ID"
```

This fails if the latest attempt or judge for any candidate is missing, incomplete or unscorable, even when the batch reports completed. A scored negative verdict is valid execution. Use the scoring and comparison commands for quality.

## Direct API access

Alternatively, set `AGENTFLOW_TOKEN` to the caller's bearer token and pass the API origin with `--base-url` (or `AGENTFLOW_URL`). The client does not load `.env`, resolve provider credentials or follow redirects. Remote origins require HTTPS; loopback HTTP supports disposable local qualification.

Prepare a JSON object matching `POST /api/v1/evals/runs`: saved question-set IDs, agent ID, candidate model/reasoning settings, optional explicit judge settings and an exact `max_cost_usd`. A candidate may also carry a display `label` and configuration `overrides` (see [Compare configurations in a run](evaluation-improvements.md#compare-configurations-in-a-run)). Use IDs from the target deployment's current catalogs.

```sh
python -m scripts.eval.product --base-url https://CANDIDATE preflight \
  --request-file run-request.json

# Explicitly consent to candidate and judge model calls. Retain the key for retries.
python -m scripts.eval.product --base-url https://CANDIDATE start \
  --request-file run-request.json --idempotency-key STABLE_REQUEST_KEY \
  --confirm-model-calls

python -m scripts.eval.product --base-url https://CANDIDATE show --run-id RUN_ID
python -m scripts.eval.product --base-url https://CANDIDATE snapshot \
  --run-id RUN_ID --output tmp/evals/candidate-receipt.json
```

Preflight does not launch work. Start submits one server-owned run and returns without polling or retrying execution. Reusing its request key preserves the product API's idempotency contract. Show and snapshot are read-only. A saved receipt contains the public run payload, including questions and answers; keep it in a private ignored location.

## Replaying the local harness scorecard

Use a disposable evaluation agent with `calculator`, `ask_question` and `write_wiki` available. Import
`eval_datasets/local/harness_scorecard.json` into the `generic` environment. The environment runs the
side-effect-free calculator on the supplied operands and loads the actual assigned artifact specs. Declaring a live tool does not assign it to the agent.
Mock web searches supply canonical sources. Core assigns citation handles in the candidate conversation,
just as it does for live searches. A result's rank starts over for each search. Check source attribution against
the cited URL, even when the answer omits the publisher name.

Put constraints on the deliverable in the user question. Use the reference to explain what counts, such as
whether a heading is allowed or which text belongs to a draft. Accept other answers supported by the trace.
Only explicit required and forbidden calls are checked mechanically. Reference calls illustrate a possible path.

Configure judge reasoning independently of candidate reasoning. For this scorecard, use
`"reasoning": {"mode": "effort", "effort": "medium"}` inside `judge` when supported, including on replays.
Preflight the cost. Explicitly omitting reasoning selects the provider default, even when the configured
judge agent normally uses reasoning. For other models, compare supported settings on the same evidence
before adopting a profile. Keep the deployed agent and candidate settings unchanged during calibration.

To evaluate a judge change, snapshot the run before rejudging the same candidate attempts. Check the candidate
IDs and answers match, then review disagreements against the trace. A change in pass rate alone cannot establish
judge accuracy. Use separately labeled examples for calibration.

## Review and verify a completed local benchmark

Run these read-only commands as the operator of the disposable evaluation database. Use the same tenant and run
as the product snapshot. Keep the packet private because tool results and answers can contain sensitive data.

```sh
python -m scripts.eval.benchmark --tenant TENANT --run-id RUN --blind-review > packet.json
python -m scripts.eval.benchmark --tenant TENANT --run-id RUN \
  --expected-updates eval_datasets/local/fixtures/harness_updates.json
python -m scripts.eval.product calibrate --receipt snapshot.json --labels labels.json
```

The shuffled packet contains the original questions, references, answers, calls and artifact snapshots from
first-attempt model judgments. It excludes judge responses and model settings. Text can still self-identify.
Reviewers should judge the requested outcome independently. Record one adjudicated label per exact attempt.
Offline calibration lists abstentions separately and excludes them from agreement statistics.

```json
{"labels":[{"run_id":"RUN","judge_attempt_id":"JUDGE","annotator_id":"reviewer","verdict":"insufficient_evidence"}]}
```

Use `pass` or `fail` when the evidence is sufficient. Keep disagreements for diagnosis and use a representative
sample to estimate error rates. A repeat judgment on the same answer measures consistency, not accuracy.

The state file maps scenario IDs to the complete expected persisted mock updates for each first candidate attempt.
Only listed scenarios are checked. A different value or an extra write fails (exit 1). Missing evidence cannot
pass (unverified attempts exit 2). An empty object requires an observed session with no updates. A final snapshot
cannot distinguish identical repeated writes. Use a fixture ledger or an explicit turn prohibition for that case.
The wiki case checks the saved page after a missed confirmation and prohibits another write on the follow-up.

## Compare judges and verify trace facts

For a judge comparison, rejudge **all** completed candidates with a second model on the same run.
Repeat with the original judge for a separate consistency measurement. Keep reasoning settings fixed.
Use the attempt numbers from the saved run. A selective replay can bias the comparison.

```sh
python -m scripts.eval.benchmark --tenant TENANT --run-id RUN --replay 2 \
  --trace-checks eval_datasets/local/fixtures/harness_traces.json
python -m scripts.eval.benchmark --tenant TENANT --run-id RUN \
  --durable-checks eval_datasets/local/fixtures/harness_durable.json
```

This reads first candidate attempts and the requested judge attempts in two queries, including the
latest human review for each exact judgment. A changed retained message or judge contract invalidates
a pair. Only completed model verdicts contribute to `paired` and `changed`. Inspect coverage before
comparing groups. Use the product run receipt for per-attempt cost and duration and `calibrate` for
agreement with independent human labels. Missing labels remain unknown. Never copy a label to a replay.

The trace report lists candidate attempt IDs in `failures` and the specific judge attempt IDs that passed
those candidates in `unsupported_passes`. Inspect the failed checks alongside the verdicts before assigning
a cause. This audit preserves the original judgments and human labels.

Durable checks read published artifacts and question records directly from the candidate conversations,
including candidates without a judge verdict. The generic environment runs ask_question live. A normal
later message is separate from submitting the answer form. The integration suite exercises that form,
including free text, choice, skip, duplicate submission and follow-up delivery.

Each named check lists scenario IDs and a JSON Schema (draft 2020-12) over the retained trace's
`events` and `artifacts` (earlier snapshots carry a turn number). Keep trusted schema files local. Use an empty JSON object to compare
judges alone. Tool results can be checked even when grading fails after the input was saved. Exit 1
indicates a failed trace check. Exit 2 indicates unavailable trace evidence, including deterministic
tool-rule verdicts without a model input. Missing requested scenarios invalidate the comparison.

The scorecard checks for a calculator result, a pending three-step plan and unaddressed draft fields.
These facts do not establish that the model used the right operands, wrote a useful plan or produced a
draft at all. Inspect the response and use the separate state verifier for committed writes. A missed
check never rewrites a stored model verdict.

The generic environment scripts question replies. For real persistence, delivery during a running turn,
and exactly one follow-up after an answer or skip, run
`uv run pytest tests/integration/test_nonblocking_questions.py --no-cov` against disposable PostgreSQL
and Redis. These tests drive the response endpoint and outbox worker with scripted model calls.

## Export product scores

Score a retained snapshot with the same scorer used by the product dashboard queue:

```sh
python -m scripts.eval.product score \
  --receipt tmp/evals/candidate-receipt.json --candidate-position 0
```

This offline command returns the canonical content-free `ProductScoringReceipt`: the recorded configuration,
question/reference hashes, selected candidate and judge attempt IDs, model/reasoning identities, judge-contract
hashes and binary verdicts. It invokes no model or API and does not convert product verdicts into legacy five-dimension
scores. Every selected candidate and latest judge must be complete with consistent per-turn evidence and a recorded
judge contract. Missing, ambiguous or unversioned evidence returns exit 2 with `status: incomparable`.

## Paired verdict comparison

Export a baseline and candidate receipt from completed product runs, then compare them without model or network calls:

```sh
python -m scripts.eval.product compare \
  --baseline tmp/evals/baseline-receipt.json \
  --candidate tmp/evals/candidate-receipt.json
```

The default candidate slot is zero in each run; `--baseline-position` and `--candidate-position` select another explicit slot. This checks a same-configuration replay: frozen agent configuration, each question/reference/fixture input, candidate model/reasoning and exact per-call settings digest, judge model/reasoning and retained judge contract must agree. Every selected candidate and its latest judge must complete, with consistent per-turn evidence. Missing, ambiguous, changed or unversioned evidence is incomparable, never a passing zero-row result.

Current candidate responses include `request_overrides_sha256`, computed from the exact persisted per-call override object (including explicit null). Comparisons check that digest as well as model and reasoning, so a changed output limit, temperature, prompt overlay or resource selection cannot silently count as a same-configuration replay. Raw override payloads are not exported. Older snapshot files lacking both a digest and retained override evidence remain readable, but cannot authorize a comparison: take a fresh read-only snapshot of the same saved run to obtain the existing stored evidence. No new candidate or judge call is needed. This does not change immutable promotion/scoring receipts or infer provider-resolved defaults.

Each question's latest verdict is compared separately. Any baseline pass that becomes a fail returns exit 1, even when another question improves and the aggregate pass rate is unchanged. Comparable runs without regressions return 0. Incomparable or malformed input returns 2; HTTP request failure returns 3. The JSON report includes both run IDs, exact receipt hashes, reference hashes and the attempt/judge IDs behind each decision.

Migration `0390_evaluation_judge_contract` adds nullable retained judge provenance. The worker captures the framework instructions, static judge role, response schema, serialization version and their digest in the claimed attempt's transaction before dispatch. Existing attempts remain null; reading them never invents the current rubric. Increment `JUDGE_SERIALIZATION_VERSION` whenever section framing, identity blinding, redaction or truncation semantics change.

This is a comparison of persisted product verdicts. It does not attest which source revision was deployed behind an API origin, calibrate stochastic judge accuracy, or provide a candidate deployment. A required PR/release model-quality gate still needs an isolated candidate target, pinned source and dataset baseline, explicit spend authorization, and retained run receipts. The remote dashboard dispatch workflow is not that gate.

Lab evaluation seeds retain the source attempt’s judge contract. Promotion requires every selected and paired-baseline verdict to retain that same contract, judge model and reasoning. Rejudging one side under a different rubric cannot authorize promotion. Existing Lab sessions with an unversioned source remain readable, but require a new versioned baseline and Lab session before promotion; historical provenance is never inferred from current code.

Calibrate the product judge against human labels without another model call:

```bash
python -m scripts.eval.product calibrate \
  --receipt baseline.json --receipt candidate.json --labels human-labels.json
```

A signed-in tenant reviewer can record a verdict on a completed, versioned judge attempt. Start with revision zero for an unreviewed attempt. To correct a label, supply the revision returned by the API. Conflicting edits require reloading the label. Each correction retains the prior reviewer, verdict and timestamp.

```sh
python -m scripts.eval.product review --run-id RUN_ID --judge-attempt-id ATTEMPT_ID --verdict fail --expected-revision 0
python -m scripts.eval.product labels --run-id RUN_ID > tmp/evals/human-labels.json
python -m scripts.eval.product agreement --run-id RUN_ID
```

The exported labels can be passed directly to `calibrate --labels`. An empty current export produces the same
zero-label, empty-group diagnostic as the API; it provides no agreement or quality measurement. Automated scores
and promotion decisions continue to use the original model verdict. Calibration compares it with the reviewer’s assessment.

The labels file identifies the exact persisted attempt, including an older attempt when that is what the reviewer inspected:

```json
{"labels":[{"run_id":"eval_run_id","judge_attempt_id":"judge_attempt_id","annotator_id":"reviewer-id","verdict":"fail"}]}
```

The agreement endpoint groups the latest human review of each labelled attempt by judge model, reasoning and retained rubric. Each group reports the sample count, confusion matrix, agreement, true-positive and true-negative rates, and Cohen’s kappa. A rate with no observations in its denominator is null. An unlabelled run returns zero labels and an empty group list. Rejudging a question counts only when a reviewer labels the new attempt.

The offline command computes the same measures from exported receipts, retains exact attempt references and hashes the bytes it evaluates. It refuses missing or unversioned attempts and ambiguous labels. Exported labels can be edited locally. The authenticated run report reads reviews from the product database.

The former TSV calibration command used dashboard scenario IDs and could not identify an exact product judge attempt. For existing TSV studies, retain the historical report. New studies use product run and judge-attempt IDs.

## Experiment consumer

`scripts.eval.experiment` now starts and observes product runs through the same client. It no longer launches
`run.py`, a standalone judge or a dashboard upload. Its execution interface uses a product request and retained
baseline snapshot; the former Cloudflare dataset/tag flags are deliberately not translated into unrelated product
question-set IDs or fabricated quality dimensions.

```sh
python -m scripts.eval.experiment --base-url https://CANDIDATE \
  --baseline tmp/evals/baseline-receipt.json --request-file run-request.json \
  --idempotency-key REVIEWED_EXPERIMENT_KEY --confirm-model-calls \
  --output tmp/evals/experiment-comparison.json

# Review an already accepted run; this mode never starts candidate or judge work.
python -m scripts.eval.experiment --base-url https://CANDIDATE \
  --baseline tmp/evals/baseline-receipt.json --candidate-run-id RUN_ID \
  --output tmp/evals/existing-run-comparison.json
```

A new execution requires an explicit positive `max_cost_usd`, available capped preflight, spend consent and a
stable key. The output's `.operation.json` sidecar binds the exact request-file and baseline bytes, API origin,
key and selected positions. A lost acceptance response retries the same request/key. Once an accepted ID is
saved, recovery only reads that run. Failure and timeout retain its identity; they never rerun or rejudge it.
The completed `.candidate.json` snapshot is retained, so reopening a completed comparison uses the same scored
attempts without a request or silent replacement by a later rejudge. A different request, baseline or target needs
a separate output location. Output paths cannot overwrite the request or baseline. No bearer/provider key is
written into the operation receipt. Run snapshots can contain private eval inputs and answers; protect those
local files as you would an explicit product snapshot.

The comparison remains a same-configuration regression replay: source configuration, question/reference/fixture
content, candidate model/reasoning and versioned judge contract must match. It reports every new failure even
when another question improves. A changed source, model, rubric or unversioned baseline is incomparable, rather
than a quality improvement. Use Lab's paired validation workflow for an authored configuration change. Exit0
means no regression in comparable retained evidence, exit1 a regression, and exit2 a failed, pending, malformed or
incomparable operation. Neither this client nor its receipt attests the deployed source revision or establishes
hosted model quality.

Historical scored TSVs and existing dashboard reports remain readable without another judge:

```sh
python -m scripts.eval.report --results historical-scored.tsv --compare BASELINE_TAG CANDIDATE_TAG
```

The old TSV reader/report/upload modules and historical dashboard routes are preserved. The migrated experiment
command does not append binary product results into the older five-dimension TSV history.

## Paired dashboard consumer and remaining adoption boundary

The isolated `agentflow-evals` candidate based on `468c11060adda2cc02260caf81d62c5ccc1fb584` now has an explicit
Product runs queue and binary-result view. Core's compatible local runner advertises `product_eval_v1`; old runners
cannot claim product jobs, while historical replay/judge jobs and five-dimension D1 rows remain readable.
Product input names saved product question sets and a saved agent, requires a positive cap and explicit consent,
and binds the exact API origin, request hash and request key. The product result records exact run/candidate/judge
IDs, binary verdicts, and versioned reference/rubric hashes, without copying questions, answers or credentials into D1.

Set `EVAL_PRODUCT_API_ORIGIN` (or the existing `EVAL_RUNNER_FORCE_BASE_URL`) to the exact trusted API origin before
attaching credentials. `EVAL_PRODUCT_TOKEN` accepts an existing effective-human bearer; otherwise the existing
user/M2M resolver is used. Only the bearer is forwarded: unsigned tenant/user headers do not establish delegation.
The product API verifies the actual effective human. Recovery binds its retained authority hash and refuses an
identity/scope change rather than creating work under another actor.

Core migration `0419_eval_request_receipts` retains caller-owned request identities after terminal job deletion,
with a tombstone after explicit run removal. `GET /evals/requests/{key}` recovers a retained acceptance and
`POST /evals/requests/{key}/cancel` durably fences cancellation before attempting normal run cancellation. The
capture trigger also protects mixed-version creates. Backfill releases source/FK locks after each indexed 512-row
page; incomplete/conflicting historical evidence refuses migration without erasing prior evidence.
The dashboard's additive `0011_product_eval_receipts.sql` stores claim fencing, product execution metadata and
binary evidence on existing queue jobs. Recovery requeues the same job/key; cancellation revokes a current claim
and reuses that queue. Neither operation schedules a second candidate or a standalone judge.

Targeted local proof covers actual SQLite queue/migrations, normal Core PostgreSQL run creation and worker
execution with a scripted provider, lost acceptance, owner changes, missing auth, cancellation and native browser
display of the retained binary result. No external paid model was invoked. The hosted workflow, current deployed
consumer/API versions, actual signed service delegation, product question-set selection and hosted adoption are
separate installation evidence. No hosted settings, workflow, dataset or deployment was changed. Legacy queued jobs record a migration failure before execution; legacy enqueue and schedule execution return an actionable conflict. Historical reports and schedule records remain readable. Old workers cannot claim jobs from the updated dashboard. No binary verdict is converted into fake 5D scores.

`failure_report/summarizer.py` uses its report prose LLM client, but produces explanatory prose after scores
are loaded. It is not another scorer or calibration verdict and the experiment command does not invoke it.


## Retiring the standalone live lane

This version removes `scripts.eval.run`, `scripts.eval.judge` and their separate rubric.
The product worker owns candidate execution, the binary judge, retained rubric receipts
and human calibration. Dashboard enqueue, recovery and cancellation use the existing
queue-drain workflow; each explicit request issues at most one workflow dispatch.
Retrying dispatch targets the same fenced queue job and product request key. A missing
GitHub configuration or dispatch failure is visible without losing queue acceptance.

Legacy enqueue and schedule execution return `legacy_eval_migration_required`; old
workers cannot claim new jobs. Compatible workers mark retained legacy jobs failed
with migration guidance before any model call. Job/run links, historical scores and
schedule records remain available. Dataset IDs are never remapped into product
question-set IDs. Import refuses local argument predicates and other controls absent
from the product question schema rather than dropping their meaning. The generic
recorded-trace predicate replay and source-bound held-out safety gate remain non-paid
engineering checks, not alternative judges.

Adopt compatible dashboard and Core workers together, retain historical artifacts,
and drain older live runners under the installation's rollout process. Configure the
trusted product API origin, effective-human credential, existing workflow target and
reviewed product question sets. Hosted adoption, required-check settings and paid model
quality qualification remain installation evidence; this change modifies none of them.

## Execution stages and scoring evidence

`EVALUATION_CANDIDATE_CONCURRENCY_LIMIT` (default 8) bounds candidate executions and
`EVALUATION_JUDGE_CONCURRENCY_LIMIT` (default 4) bounds judge executions per tenant per process. All runs of a tenant
share both limits: a freed turn goes to the run holding the fewest, so a run that starts while another fills the limit
progresses at once instead of waiting for it to finish. An execution waiting for its turn holds no database session.
A judge-sized handoff queue bounds each run's completed candidates awaiting scoring. Provider concurrency and
user/tenant/run budget admission still apply. These are not installation-wide provider limits. Shared frozen execution settings load once per job claim; attempt context
loads once per bounded claim page. Attempt transitions, cancellation, integrity checks and charge admission
remain independently verified.

A required/forbidden tool violation yields a deterministic `fail` with `verdict.method=tool_requirements`.
It records no judge conversation or provider calls, and its `turn_verdicts` contains only violating turns.
Other turns are unscored. Model verdicts have `method=model` and include every turn. Calibration separates these
methods so deterministic checks do not inflate model-judge agreement. Both methods retain the same versioned
pipeline contract, allowing a pass-to-deterministic-fail regression to be detected.

Internal judge input has a one-million-character serialization ceiling and a model-specific input budget.
Public messages and question fields retain the 32,000-character limit. Evidence beyond either judge limit yields a failed scoring attempt with
`error_category=insufficient_judge_evidence`, no verdict and no judge model call. The candidate remains completed;
inspect its retained conversation before adjusting the question or scoring capacity. An unscored attempt cannot
pass a regression or promotion gate. A judge that receives the evidence but cannot determine the outcome
can also return `insufficient_evidence`. This records the same category with a provider call and no grade.
Serialization `agentflow-judge-json-sections/v5` binds these semantics;
comparisons against a different retained contract remain incomparable.

Trial summaries expose `confidence_lower`, `confidence_upper`, `confidence_level=0.95` and
`interval_method=question_hoeffding`. Each independent question contributes its mean across repetitions as one
bounded observation. The two-sided Hoeffding interval is deliberately conservative, remains non-degenerate for
all-pass/all-fail samples and does not narrow merely because the same questions were repeated. Its interpretation
assumes independent, representative questions; hand-picked tuning cases do not establish population quality.
The paired question-level sign test remains a separate comparison. The response schema names the interval by
its method rather than exposing Wilson bounds for correlated repetitions.
