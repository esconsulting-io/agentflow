---
name: agentflow-evals
description: Review, run, and troubleshoot AgentFlow product evaluations, durable candidate and judge attempts, scoring receipts, human calibration, and Agent Lab trials.
---

# AgentFlow evaluations

Use the authenticated product lifecycle described in `docs/product-evaluation-cli.md`.
Read the selected checkout's instructions and inspect its implementation before running commands.
Preserve dirty checkouts; use an isolated worktree for changes.

## Execution and evidence

Trace the complete path:

```text
saved or extension-packaged question sets
  -> POST /api/v1/evals/runs (frozen questions, settings and idempotency identity)
  -> durable batch lease and independently bounded candidate/judge stages
  -> ordinary automated chat, tool runtime and registered eval environments
  -> persisted candidate and judge attempts
  -> product scoring receipts / paired regression / human calibration
```

Owning code:
- `agentflow_core/app/endpoints/evals.py`: API, worker orchestration and the ordinary chat boundary.
- `agentflow_core/evaluation_runs/evaluation_run_service.py`: durable ownership, attempts and budgets.
- `agentflow_core/evaluation_runs/reports.py`: attempt measurements and reports.
- `agentflow_core/evals/judge_input.py`: trace curation, blinding, tool requirements and complete evidence.
- `agentflow_core/evals/judge_contract.py`: retained rubric, output schema, verdict parsing and serialization digest.
- `agentflow_core/evals/work.py`, `outcomes.py`: bounded work pages, frozen setup and terminal attempt value types.
- `agentflow_core/evals/regression.py`, `trials.py`, `calibration.py`: offline scoring and statistical evidence.
- `agentflow_core/evals/attempt.py`, `context.py`, `dispatcher.py`: environment leases and fixture isolation.
- `scripts/eval/product.py`, `experiment.py`, `product_queue.py`: clients of the same product lifecycle.

Record the deployed source evidence separately from the run's configuration fingerprint. Product receipts retain
question/reference and judge-contract hashes; those hashes alone do not attest deployed source, dependencies or
extension code. Product question-set IDs, packaged dataset names and historical dashboard datasets are distinct.

Turns in one candidate share a conversation and execute sequentially. Repetitions own fresh candidate slots;
reruns retain history and do not become additional statistical samples. Candidate outcomes, judge failures,
unknown provider outcomes and cancellation remain distinct. Unknown spend retains its hold; never blindly retry
an execution that may have reached a provider.

Candidate and judge concurrency are separately bounded per job. A judge-sized queue applies backpressure.
Shared frozen setup loads once per job claim; work contexts load by bounded claim page. Authorization,
configuration-integrity, ownership, cancellation and provider-admission checks remain live at their boundaries.

## Scoring semantics

- Required and forbidden tools are checked against each turn's actual trace, including delegated calls.
- A violation produces a deterministic conversation failure with `verdict.method=tool_requirements`, no judge
  conversation or model spend, and only the failing turn verdicts. Omitted turns are unscored, never inferred passes.
- Model scores use `method=model` (also the default on historical model verdicts) and require all turn verdicts.
- Full blinded evidence must fit the judge message limit. Oversized evidence produces a failed scoring attempt
  with `error_category=insufficient_judge_evidence`, no verdict and no judge model call. Inspect the retained
  candidate conversation; do not treat the failure as an agent-quality verdict or silently trim evidence.
- Changes to framing, deterministic rules, redaction or evidence fitting require a serialization-version bump.
  Old receipts remain readable; do not manufacture current provenance for them or compare different contracts.
- Human calibration identifies exact judge attempts and groups by model, reasoning, contract and scoring method.
- Trial confidence bounds use independent question clusters, not the number of repeated attempts. The 95%
  question-level Hoeffding interval is conservative and assumes independent, representative questions. Paired
  sign-test evidence is separate; tuning-set results do not establish held-out quality.

## Safe entry points

Use `python -m scripts.eval.product --help` and the current product CLI documentation for exact arguments.
Preflight, show, snapshot, score, compare, labels and agreement are read-only with respect to candidate execution.
Start and experiment execution require explicit model-call consent, a positive cap and a stable idempotency key.
Do not expose bearer/provider credentials or private run content in public artifacts.

The source-bound safety replay in `docs/eval-ci-gate.md` exercises deterministic framework contracts. It is not a
model-quality benchmark or proof of a deployed consumer composition. Historical TSV report/upload modules read
historical evidence; they are not a second product replay engine or judge. Verify hosted dashboard adoption and
provider-backed model quality separately. Do not deploy, publish or run autonomous source-mutating experiments
without authorization.

## Verification

Follow the repository test charter and code-change verification skill. Prioritize real worker/API boundaries:
- independently bounded stages, backpressure, cancellation and claim loss;
- constant shared-setup reads across run sizes;
- deterministic multi-turn failure without provider calls or invented turn passes;
- oversized evidence never yielding a verdict;
- exact scoring/calibration provenance and question-level statistical uncertainty.

Use disposable PostgreSQL/Redis state for integration and local-app checks. A scripted provider validates runtime
wiring and persistence, not stochastic answer quality. Missing services, skipped cases and startup failures are
unverified or blocked evidence, never passing evals.
