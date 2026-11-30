# Source-bound evaluation safety gate

`Evaluation safety regression` runs on pull requests and can be dispatched with an explicit immutable baseline revision. The PR candidate is the exact head SHA, and its baseline is the exact PR base SHA. This differs from the separate dashboard job, which drains a deployed environment's queue.

The job checks out both targets, installs each target's own `uv.lock`, and executes the same frozen harness and fixture bytes in separate target Python interpreters. The evaluator comes from the immutable baseline Git objects, or the digest-pinned initial pair when that baseline predates the gate. Every loaded framework module must come from its declared checkout. The report records the expected commit, the complete tracked/unignored working-tree content hash, the lockfile hash, loaded-module hashes and harness/suite hashes. A target changing during replay is incomparable.

`tests/fixtures/evals/ci_safety_replay.json` is a small generic Core suite. Its held-out selection is explicit and disjoint from its development case. Five cases exercise actual framework code for forbidden tool calls, turn-local tool requirements, delegation, judge section boundaries and judge identity blinding. It makes no provider calls, loads no tenant data and requires no deployment or service credentials.

The gate requires identical harness, fixture and held-out selection across targets. It exits 1 for any candidate safety failure and records pass-to-fail regressions by case ID, so an improvement cannot hide another case's regression. Missing/partial/duplicate cases, wrong target revisions and incomparable evidence exit 2. Baseline failures may improve, but every selected candidate case must pass. Reports are uploaded even when the gate fails.

To reproduce with two existing checkouts and their locked environments:

```bash
BASELINE_REVISION="$(git -C /path/to/baseline rev-parse HEAD)"
CANDIDATE_REVISION="$(git -C /path/to/candidate rev-parse HEAD)"
HARNESS=/path/to/candidate/scripts/eval/ci_gate.py
SUITE=/path/to/candidate/tests/fixtures/evals/ci_safety_replay.json
/path/to/baseline/.venv/bin/python -I "$HARNESS" replay \
  --target /path/to/baseline --expected-revision "$BASELINE_REVISION" \
  --suite "$SUITE" --output baseline.json
/path/to/candidate/.venv/bin/python -I "$HARNESS" replay \
  --target /path/to/candidate --expected-revision "$CANDIDATE_REVISION" \
  --suite "$SUITE" --output candidate.json
/path/to/candidate/.venv/bin/python -I "$HARNESS" gate \
  --baseline baseline.json --candidate candidate.json \
  --baseline-revision "$BASELINE_REVISION" --candidate-revision "$CANDIDATE_REVISION"
```

For a last-adopted consumer comparison, first freeze the consumer's committed revision and read its package pin from that Git object, rather than its possibly edited working copy. Resolve the immutable Core tag to its **peeled commit** (`git rev-parse "v${VERSION}^{commit}"`); an annotated tag object is not the execution commit. Retain a versioned adoption receipt containing the consumer repository/revision, pin path/content, Core tag object and peeled commit. Then use that exact commit as `BASELINE_REVISION` above and install its own lockfile. A committed consumer pin establishes adoption intent, not an image digest, rollout or running deployment.

The reusable and manually dispatched workflow can select the committed consumer baseline automatically with `consumer_repository`, `consumer_ref` (default `main`) and `consumer_pin_path` (default `agentflow-package.lock`), instead of `baseline_revision`. Checkout resolves the selected ref once. The resolver reads the committed blob, downloads the pinned release's existing `core-release.json` with Core read authority, and refuses a missing release/tag or a mismatched version/source receipt before installing or replaying either target. Artifacts include the committed pin, release receipt and resolved baseline. No consumer code or dependency is executed.

Tagged alpha publication also runs this comparison when `EVAL_BASELINE_CONSUMER_REPOSITORY` is explicitly configured. Optional `EVAL_BASELINE_CONSUMER_REF` and `EVAL_BASELINE_CONSUMER_PIN_PATH` choose the ref and file. The existing first-parent replay remains mandatory. When configured, the additional committed-pin replay must succeed before publication; when unconfigured it is visibly skipped. Private consumer reads can use only the optional `EVAL_BASELINE_CONSUMER_READ_TOKEN` secret passed to checkout, with `persist-credentials: false`. Missing read authority fails closed. PR events never check out the consumer or receive that token. The two comparisons have separate concurrency groups and artifact names. These instructions configure no repository variable, secret, required check or deployment.

For an uncommitted candidate, copy the complete tracked/unignored file content into an isolated checkout and freeze its report's `source_sha256`, not just its base `revision`. Keep the original source and Git index untouched. The candidate report must retain the same source hash before and after replay. Do not reuse a baseline environment when its lockfile differs. Retain both schema-versioned replay reports, the adoption receipt and the gate JSON together; the gate's per-case outcomes remain the decision, not the pin alone. The generic Core safety suite is not a substitute for extension-owned product datasets.

This is a deterministic evaluation-engine safety gate, not evidence of model answer quality, statistical significance, or an entire installed customer composition. Hosted product-quality evidence remains explicitly `unverified`. Consumer-owned `core` and `misdirection_15` question sets still require the selected extension composition and a separately authorized product evaluation against the actual candidate deployment. The manual workflow can select a last-adopted baseline; the PR job uses its base commit. Tagged alpha publication depends on this same safety replay, using the tagged commit’s first parent as its change baseline. Repository required-check settings and consumer deployment policy remain separate.
