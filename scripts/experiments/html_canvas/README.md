# HTML canvas development benchmark

An opt-in comparison of generation quality, not a production checking framework or CI quality gate.
It makes real, billable provider requests. Use only a bootstrapped disposable local tenant/database.
Normal model policy, spend checks and usage accounting stay enabled. No artifacts or conversations
are created. The script requires ENVIRONMENT=local and a loopback DATABASE_URL; this verifies the
address, not database disposability. Confirm isolation yourself before running it.

## Run

From the core repository with local database/Redis settings and normal provider credentials configured:

```bash
PYTHONPATH=. uv run python scripts/experiments/html_canvas/run.py \
  --tenant YOUR_LOCAL_TENANT --output /tmp/canvas-run-01 --case scorecard --case svg-labels

# All 20 briefs, paired baseline/improved prompts, three samples per pair:
PYTHONPATH=. uv run python scripts/experiments/html_canvas/run.py \
  --tenant YOUR_LOCAL_TENANT --output /tmp/canvas-run-02 --repeats 3
```

The default model is the tool's configured helper model. Use `--model PROVIDER/MODEL` with another
output directory to compare a stronger model. No model fallback is allowed. Keep concurrency,
reasoning policy, source fixtures and viewing sizes the same across comparisons.

`baseline-prompt.txt` freezes the production prompt from core revision
`852c47f79da0221e0dab703f4b9887f16daa57d0`. Improved uses the actual current prompt, including the
pinned Anthropic guidance. Both use the production provider adapter, JSON schema, safety validator,
and at most one existing safety-repair call. They do not run the main agent, persistence, UI, or
automatic visual review. Measured latency is helper generation and validation, not chat latency.
SDK/provider retries remain part of that elapsed time; `safety_repairs` counts only model repair calls.

Every result saves its prompt/hash, model, complete HTML, provider-reported token usage per call,
elapsed time and error outcome. Failures stay in the denominator. Output never overwrites a run.
`summary.json` reports generation success, safety repairs, total tokens, median and p95 duration;
it explicitly leaves visual quality unreviewed. No dollar-cost estimates or invented measurements.

## Render and review

Use the SPA development viewer at `/scripts/benchmarks/html-canvas.html`. Load the run's
`results.json`, then review samples at 320, 560, 800 and 1280 CSS pixels. It uses the real
`SandboxedHtmlFrame` and CSP, not an imitation. Scroll to inspect the whole document. Sample labels
hide model/variant until you reveal details; shuffle order with a different run seed across repeats.

Record one row per sample and width in a separate CSV:

```text
sample,width,readable,facts_correct,brief_preserved,accidental_clipping,notes
Sample 1,320,yes,yes,yes,no,
```

Review all sizes after fonts finish loading; also test fallback fonts, 200% browser zoom and one
real inline/expanded app flow. Look for hidden metric digits, SVG edge labels, overlapping text,
and excessive shrinking. Intentional decorative overlap, vertical document scrolling and local
wide-table scrolling are legitimate. Read the case's review note; geometry alone is not a verdict.
The edited-values fixture exercises layout after longer data, not the actual edit/save protocol.

Only compare quality after human review. A smoke run and a single sample per brief cannot establish
a reliable winner or meaningful tail latency. Before adopting a stronger default model or automatic
screenshot review, use repeated paired samples and report cost, failures, unnecessary changes,
quality and end-to-end latency. Screenshot review/repair is deliberately not implemented here.

## Regression value

The 20 briefs cover numeric cards, chart labels/scales, negative and sparse data, dense series,
tables, narrative, timelines, diagrams, multilingual text, long identifiers, empty states, heatmaps,
intentional overlap and an expressive dark poster. None prescribes one mandatory layout.
