# AgentFlow Evals: recommended next work

**Status:** proposal for review; implementation work should continue as small, cumulative PRs.  
**Companion:** [current-state audit and complete PR inventory](Evals-Current-State-Audit.md).

## Recommendation

Do not add another analytics feature yet. First make the existing workflow shippable and trustworthy at its boundaries: reconcile the stack, prove extension compatibility, prove live/mock tool behavior and failure isolation in the actual SPA, then establish the real spend and worker-fleet bounds. After those gates, run the broader paid provider matrix. Keep the undefined fourth chart, quality history, external-agent adapters, scheduling, and automatic N-repeat search out of the MVP.

The user-visible acceptance rule for each implementation PR is: it lands on the cumulative branch, has one clear thing to exercise locally, and passes a browser/API flow that crosses the boundaries the change owns. Infrastructure-only work can have a concrete operator acceptance flow, but should not be split into fake UI-only PRs.

## Staged sequence

### Gate 0 — reconcile the existing stack before adding more

**Outcome:** one accurate cumulative branch, with each public PR diff and local dirty tree reconciled.

- Resolve the real parent blockers first: AgentFlow #1530/#1533, SPA #3334, UI #197, SDK #127, and identify whether their failures are code, review, or stack-base issues.
- Compare each local worktree against its remote PR head. Preserve local edits; do not force-push or silently discard them.
- Keep the current dependency order across core → SDK/UI → SPA → extension. Retarget only after the parent merges, and publish the exact cumulative SHA the user tested.
- Create no extra “cleanup” PR until the stack is green enough to tell whether that cleanup is still needed.

**Acceptance:** all PRs in the testable cumulative slice point at their intended parents; CI and review state are explicitly reported; the local app can start from that exact SHA. This is a prerequisite, not a claim that all product behavior has been proven.

### PR-sized body 1 — ship reusable question sets through the real extension package

**User can test:** open Datasets, see Syncly's packaged sets and the tenant's own set, select multiple sets for a run, and verify the run's question snapshot is stable.

- Publish the core contribution type, then update the extension lock to the exact compatible core SHA.
- Build and install the extension as a package/container; do not point tests at a dirty core source tree.
- Preserve the accepted ownership contract: packaged Syncly defaults are read-only/shared; a tenant-created set is private to that tenant.
- Make the importer limitation visible: standalone prompt/answer pairs are supported; multi-turn scenarios remain excluded until the format supports conversation sequences.

**Integration/browser acceptance:** launch the composed app with extension and without extension; verify the catalog difference, cross-tenant packaged visibility, tenant-owned isolation, selected question order, and that historical run questions/expected answers do not change when a set is edited.

**Keep out:** an arbitrary dataset editor, tenant entitlement system, arbitrary code in dataset JSON, or copied Cloudflare database semantics.

### PR-sized body 2 — prove and harden mixed live/mock tool execution

**User can test:** run one question whose trace includes one safe real tool read and one tool explicitly mocked by the selected eval environment.

- Keep one ordinary tool catalog, schema/authorization path and executor. Mock only exact registered names present in that question's environment.
- Do not add a “missing tool” fallback: absence means ordinary live execution by the accepted contract. Make that consequence visible in setup/review and avoid using irreversible live tools in acceptance cases.
- Compare the stored trace to the conversation drawer. Each call/result must appear once, have the original tool identity/arguments, and be attributed to the correct candidate; the mock must not call its real external endpoint.

**Acceptance:** a browser-launched run shows one live read and one mock result in the same candidate conversation; DB evidence agrees with the UI; the live call obeys ordinary tenant auth; no extra call or state crosses to another question/run. Use only a low-risk live read. Do not infer network isolation from the word “environment.”

**PR rule:** if this all passes as implemented, record the acceptance evidence rather than creating a code-only PR. Open a fix PR only for a concrete defect or missing user-visible safeguard.

### PR-sized body 3 — failure isolation and rerun as a user-visible flow

**User can test:** launch a small multi-question/multi-model run where controlled failures occur, watch other attempts finish, inspect statuses, and rerun one failed candidate/question.

- Inject deterministic failures at the provider/tool boundary for a request rejected before generation, candidate failure, judge failure/malformed verdict, timeout/network ambiguity, and budget denial. Avoid paying for failures that can be controlled locally.
- Preserve distinct meanings: known pre-dispatch rejection, retryable/provider unavailable, and unknown charge exposure must not collapse into a generic failed or zero-cost result.
- Confirm a candidate can remain completed when judging fails; neither failure should erase sibling outcomes.
- Confirm rerun creates new numbered history, preserves the original conversation/verdict/cost, and changes the latest eligible aggregate only when a new eligible verdict exists.

**Acceptance:** the Results page shows exact attempt statuses and actionable failure details; charts exclude unscored attempts from accuracy and expose planned/scored coverage; cost stays incomplete when charge is unknown; rerun history and conversation links remain inspectable.

**Keep out:** retrying every provider error automatically, treating all 4xx as the same failure, or a large matrix of cosmetic status-label tests.

### PR-sized body 4 — make the three charts explain themselves

**User can test:** open Results for a run containing different providers and reasoning settings and identify what each point represents without guessing.

- Add a compact provider-color and reasoning-marker legend to the existing shared chart surface or its Evals wrapper; keep accessible hover/focus details.
- Make provider colors stable rather than dependent on whichever candidate appears first in a report.
- Keep the fourth chart/history out of scope: make the reusable analytics component omit it by default, not show an empty “not available” panel unless a host explicitly asks for it.
- Keep the current three metric definitions unchanged in this UI slice.

**Acceptance:** browser test the cumulative SPA with at least two provider families and two reasoning settings; color/shape labels, point tooltips, keyboard focus, accuracy/coverage values, and the absence of the history placeholder are all clear. Verify in the actual Syncly page, not only by rendering the package in isolation.

### Gate 5 — settle spend policy and show the actual worker-fleet bound

This gate must precede a broad paid provider matrix. It combines two decisions that directly bound risk, without introducing another ledger or queue.

**Spend decision:** decide whether existing user/tenant monthly budgets are sufficient for Evals or whether a per-run ceiling is required. Current behavior enforces the existing budget when enabled but has no run-level ceiling; one run can spend the caller's remaining monthly allowance. If a cap is required, reserve it through the existing budget/accounting owner, include judge calls, account for unknown paid outcomes conservatively, and avoid a second settlement ledger. The run form should show the enforced limit/estimated exposure before dispatch.

**Worker bound:** use the deployment's actual API/worker replica maximum, `batch_jobs` claim/recovery configuration, shared per-process capacity, LiteLLM request limit, and shared RPM limiter. Calculate the fleet upper bound explicitly. Enable an existing cross-replica limiter only if the measured fleet/provider limit requires it; do not invent a distributed semaphore by default.

**Integration acceptance:** two independent workers race and claim one job once; stale generations cannot finalize recovered work; cancellation/restart and a provider response-loss boundary preserve the known/unknown distinction and do not silently redispatch uncertain paid work. Run concurrent jobs for multiple tenants/users, confirm all make progress and stay below the derived provider bound, and document the exact replica/config used.

**Local app/operator acceptance:** show queued/running/completed/failed states and recoverability with the worker running separately from API; the run remains understandable after page reload and worker restart.

### Gate 6 — full paid, cross-provider acceptance matrix

Run only after the previous gates. This is an acceptance exercise, not automatically a new PR.

- Use three distinct questions: answer-only; requires a safe live tool; requires both a live read and an explicitly mocked operation.
- Run one selected model from each requested provider family: OpenAI, Anthropic, xAI/Grok, Gemini, and an OpenRouter-hosted open-source model. Fix the judge model for the whole matrix so candidate comparisons are not confounded by different judges.
- This is 15 candidate slots (3 questions × 5 candidates), plus up to 15 judge calls, before candidate tool calls or provider retries. Estimate exposure and show the authorized user/tenant/run limit before starting.
- Verify all 15 candidate and judge records, each provider/model/reasoning configuration, candidate and judge cost/time/token attribution, all three charts, stored-vs-rendered traces, and details for each question/model. Capture browser screenshots of setup, progress, Results charts, and one candidate plus one judge conversation.
- Report actual spend and wall-clock time, not just a green badge. Distinguish model/provider errors from judge disagreement and incomplete usage.

If a provider is unavailable or unsupported in the signed-in tenant, report that exact limitation; do not silently substitute a different model and call the matrix complete.

### Later product decisions — separate scope, not MVP blockers by assumption

1. **Multi-turn question sets:** retain turn order, conversation context and expected behavior as one scenario. Decide authoring/import format before changing the existing single-turn importer.
2. **External agents:** publish an adapter only when a second concrete harness can run and return the same evidence; the current API is AgentFlow-agent-specific.
3. **Cross-run quality history / fourth chart:** decide which runs are comparable, how questions/judge/reasoning/config revisions affect cohort membership, and whether the user wants quality history or another metric. The legacy Cloudflare Pareto chart is not a substitute for this decision.
4. **Admin/reviewer permissions:** define tenant roles, run sharing, conversation/evidence grants, question-set edit/delete, and audit history before broader collaboration.
5. **Automatic N attempts/judges:** current manual reruns intentionally preserve history. Add automatic repeats only with a statistical aggregation/stop rule and per-run cost bound.
6. **Eval environment authoring UI:** remain code/package-defined until several real tenants need to create mocks without a release; do not build an arbitrary tool emulator or code editor prematurely.

## Test policy for these stages

Follow the user's current direction: no new unit tests. Prefer a small number of high-signal PostgreSQL/Redis/API integration tests for persistence, ownership, claims and failure accounting, plus browser E2E for the actual user journeys. Use a controlled provider/test server for failure injection; paid accuracy runs remain out-of-band and are not CI gates.

Every test must name the production defect it catches, assert the persisted/API/UI outcome and forbidden side effects, and be the one authoritative test for that boundary. Delete redundant tests rather than preserving them for count or coverage. Do not test copy strings as product behavior. Do not claim a browser screenshot proves the backend state; correlate it with the API/DB record. Report local E2E, CI, and paid-provider evidence separately.

## What we should not add now

- A fourth chart with undefined meaning or a cross-run leaderboard without a comparability contract.
- Another run queue, worker registry, distributed lock/semaphore, or financial ledger before proving the existing owners insufficient.
- A separate eval agent executor, tool catalog, or tool-definition system.
- A full network sandbox claim for eval environments.
- An external-agent adapter, schedule system, automatic optimizer, or dashboard-builder surface.
- Broad unit-test expansion, generated placeholder tests, or a “green” acceptance claim based only on mocks.
