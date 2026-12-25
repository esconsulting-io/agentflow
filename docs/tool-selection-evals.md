# Source-bound tool-selection studies

`python -m scripts.eval.tool_selection_study` selects reviewed probes when a
bundled tool's model-facing description or input schema changes. It uses saved
product evaluations and the existing product judge. It adds no execution engine,
model client or grading rubric.

The bundled reference set currently covers `calculator`, `python_stats` and
`python_analysis`, plus an inappropriate-tool negative. A changed tool needs a
positive required-tool probe with a complete argument predicate; forbidden-only
mentions do not establish coverage. Uncovered changed tools stop the study.
A source-only change with identical exposed contracts selects no work.

## Capture and plan without model calls

Run capture in each trusted Core checkout, naming the API origin that will run
that source's tool definitions:

```sh
PYTHON_DOTENV_DISABLED=1 python -m scripts.eval.tool_selection_study capture \
  --api-origin https://baseline.example.com --output baseline-tools.json
PYTHON_DOTENV_DISABLED=1 python -m scripts.eval.tool_selection_study capture \
  --api-origin https://candidate.example.com --output candidate-tools.json

python -m scripts.eval.tool_selection_study plan \
  --baseline-catalog baseline-tools.json --candidate-catalog candidate-tools.json \
  --dataset-file agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json --output study.json
jq '.question_set_request' study.json > selected-question-set.json
```

Capture uses the registered tool's complete provider definition, not a truncated
AST/docstring approximation. It retains git HEAD, hashes of tool-declaring files,
contract builders, dependency locks and fixture files. Hashes also distinguish
dirty tool sources from HEAD. The exact provider-request definitions must later
match the selected catalogs; a declared origin/revision alone proves no deployment.
The selected fixture source must be present and unchanged in both catalogs.
Capture and plan call no product API, tool or model.

The plan contains the reviewable product question-set request and a digest-bound
predicate sidecar. Save the selected question set through normal product
question-set authoring or `POST /api/v1/evals/question-sets`, then use its returned
ID in a normal run request. The normal importer still refuses unsupported
`required_tool_arguments`; the study does not weaken that boundary. Its explicit
projection puts prompts, reference answers and required/forbidden names into
product questions and retains complete argument predicates in the sidecar.
Attachments, turn-specific models and forced compaction are refused.

The selected agent must already have the tools assigned. Fixtures grant no
assignments. Questions use isolated effects, and before admitting new work the
study verifies the target's environment catalog has an empty live-tool allowlist
and mocks for every expected tool. A hosted D1 dataset ID is not a saved product
question-set ID.

## Use canonical product admission

First retain a completed baseline product receipt with the reviewed probes,
matching catalog origin, one candidate policy and captured request/trace evidence.
Use the normal product CLI to snapshot that run. New candidate requests need the
same canonical agent ID, candidate model/reasoning, default request settings,
selected saved question-set IDs and an explicit positive `max_cost_usd`.
Frozen `source_run_id` replays are refused: they would reuse the baseline authored
configuration rather than exercise current descriptions.

```sh
# AGENTFLOW_BASELINE_TOKEN and AGENTFLOW_TOKEN authorize their respective origins.
python -m scripts.eval.tool_selection_study run \
  --baseline-origin https://baseline.example.com \
  --candidate-origin https://candidate.example.com \
  --baseline-catalog baseline-tools.json --candidate-catalog candidate-tools.json \
  --dataset-file agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json \
  --baseline baseline-receipt.json --request-file candidate-request.json \
  --confirm-model-calls --idempotency-key reviewed-tool-study \
  --output tool-study-report.json
```

To inspect an already accepted run, replace `--request-file`, consent and key
with `--candidate-run-id RUN_ID`; that mode starts no work. Admission, capped
preflight, idempotent acceptance, saved-run recovery and polling reuse the existing
product experiment client. A lost acceptance retries the same request/key without
another preflight or rereading mutable question sets hiding the accepted run. Recovery
requires its original predicate sidecar. This command never dispatches a hosted
workflow. Exit 1 means an observed contract regression; incomplete, incomparable
or pending evidence exits 2.

The report retains both configuration fingerprints. Tool-description experiments
may change them, so this is a tool-contract observation, not the stricter
same-configuration binary-judge comparison. Candidate agent, model, reasoning and
request policy must match; product judge verdicts, attempt IDs and judge-contract
digests remain separately visible.

Each actual selected candidate conversation must retain complete final responses
and provider-request tool definitions. Missing, withheld or mismatched definitions
are incomparable. The study reads each generation call's stored request through
`/conversations/{id}/calls/{call_id}/request-snapshot?usage_event_key=...` (the
trace carries only `request_snapshot_metadata`) and retains it with the trace as
evidence. Logical `snapshot.tools` is insufficient: every generation call needs a
retained `native_http_json_request` POST body. The explicit decoders
support OpenAI-compatible/OpenRouter function frames, Responses function frames,
Anthropic `input_schema`, and Bedrock Converse `toolSpec.inputSchema.json`.
Known embedding charges are auxiliary. Other wire protocols, server tools,
duplicate names and ambiguous frames are refused. Schema values remain exact;
boolean/numeric differences are never coerced. Provider strict mode remains a
checked contract. Cache markers and routing metadata are retained separately in
native metadata hashes and complete trace archives.

Canonical trace projection owns turn ordering; existing required/
forbidden checks own selection, and the existing bounded predicate validator owns
argument matching. One observed call must satisfy the whole predicate; fields
from separate calls cannot combine. These are request-selection/argument
observations, not evidence that an external side effect completed.

Per changed tool, the report gives selection, argument and combined-contract pass
rates and baseline deltas. Argument sample counts include only turns with an
argument predicate. Any previously passing case that now fails is reported even
when aggregate rates hide it. Passing product judge verdicts cannot hide an
argument regression. This is observational comparison; it does not establish
that every other deployment behavior stayed fixed or calibrate judge accuracy.

## Retain and recompute evidence offline

Beside the report, retain `.study.json`, `.operation.json`, `.candidate.json`,
`.baseline-traces.json` and `.candidate-traces.json` with the original baseline
receipt and source catalogs. The trace archives bind run, catalog, selected policy
and predicate sidecar digests. Raw trace archives contain prompts and tool
arguments. Resuming uses the retained evidence; another binding or an incomplete
archive is refused.

```sh
python -m scripts.eval.tool_selection_study compare \
  --baseline-origin https://baseline.example.com \
  --candidate-origin https://candidate.example.com \
  --baseline-catalog baseline-tools.json --candidate-catalog candidate-tools.json \
  --dataset-file agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json \
  --baseline baseline-receipt.json --candidate-receipt tool-study-report.candidate.json \
  --baseline-traces tool-study-report.baseline-traces.json \
  --candidate-traces tool-study-report.candidate-traces.json --output recomputed.json
```

Offline comparison reruns the same evidence checks and predicates. It calls no
API, model or fixture dispatcher. Protocol tests use recorded HTTP responses to
prove orchestration, provenance refusal, lost-acceptance recovery and exact deltas;
those tests do not establish real model selection quality. A real study needs the
explicitly authorized product runs and retained evidence above. Attach the report,
changed-tool list, catalog/source identities and case regressions to the PR; the
CLI does not post messages or infer model quality from fixture-dispatch success.

## Historical no-paid predicate replay

The generic recorded-trace checker remains available independently:

```sh
python -m scripts.eval.tool_selection_replay \
  --dataset-file agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json \
  --trace-file recorded-tool-traces.json --output predicate-replay.json
```

Its trace object names every `SCENARIO_ID:turn:N` exactly once and uses canonical
`user_message` and `tool_request` events with `tool` and `arguments`. It executes
no agent or model, and reports model quality unverified. The fixture-dispatch and
source-bound CI safety gates prove their own contracts. Neither substitutes for
model-selection observations. Historical TSVs remain readable through
`scripts.eval.report`; the standalone paid replay and five-dimension judge stay
retired.
