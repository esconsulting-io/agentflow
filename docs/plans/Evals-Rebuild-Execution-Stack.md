# Evals Rebuild: Cumulative PR Execution Plan

## Purpose

Rebuild the first eval slice from current `main` in small, reviewable, locally runnable stages. Each stage must
leave the application in a concrete state that can be exercised manually, while the cumulative branch preserves all
previously accepted behavior.

The existing `codex/evals-phase-0-latest` checkpoint is a source of candidate implementation and design evidence,
not the base of the new PR stack. It is intentionally not submitted as one large PR.

## Local authenticated SPA acceptance

Run the SPA from the matching `snc-spa` worktree with its AgentFlow REST client pointed at the local API:

```bash
VUE_APP_AGENTFLOW_API_URL=http://localhost:18011 GITHUB_TOKEN=dummy \
  ./node_modules/.bin/vite --mode dev-next --host localhost --port 8080
```

The shell override is required because `.env.dev-next` points the AgentFlow client at the remote dev API; it does not
change the dev-next GraphQL endpoint. Keep API auth enabled, use a ready local database and Redis, and enable normal
budget admission before any paid run. Complete the real Auth0 login manually in the browser. Before accepting a paid
run, verify the SPA's compiled AgentFlow API URL and the signed-in user's budget authority.

## Vocabulary

Use plain names that describe the behavior rather than research terminology:

| Legacy term | Canonical term for the rebuild | Meaning |
|---|---|---|
| eval world / fixture world | eval environment | Controlled data and tool behavior used by an evaluation |
| fixture data | eval data | The records/files/pages loaded into an eval environment |
| world session | eval session | Durable state for one evaluation |
| `WORLD.json` | `ENVIRONMENT.json` | Structured definition of an eval environment |

Eval must use the existing tool registry, schemas, catalog, approval, executor, capture, persistence, cancellation,
and error paths. The eval environment supplies controlled data through the smallest possible dependency seam at the
external boundary of an existing tool. The tool itself performs reads and writes normally. The harness seeds isolated
data before a run, lets the existing tool update it, and reads the final data afterward to verify the expected result.
There is no separate eval data-change or dispatch system unless an existing production contract already requires one.

The tool execution rule is exact: if the selected eval environment defines an interaction for a registered tool's
name, that tool call uses the environment result; otherwise the ordinary tool implementation runs with normal
credentials, approvals, permissions, provider calls, and side effects. An eval environment is not a network sandbox.
This intentionally replaces the earlier fail-closed proposal for tools absent from an environment. Paid or
side-effecting tools must be explicitly mocked when a deterministic, isolated run is required.

Keep `fixture` only where it means ordinary test data or a temporary test fixture. Do not use `sandbox` as a core
contract unless the implementation proves process, storage, and network isolation; the current business-egress guard
alone does not justify that security implication.

The rebuild must not preserve both vocabularies through aliases. This is unreleased branch-local work, so the rename
should be complete within the owning PR, including code, migrations where safe, tests, and documentation.

## Branch and PR model

```text
main
└── codex/evals-rebuild-01
    └── codex/evals-rebuild-02
        └── codex/evals-rebuild-03
            └── codex/evals-rebuild-04
                └── codex/evals-rebuild-05
                    └── codex/evals-cumulative
```

- Each PR is based on the preceding PR branch, so GitHub shows only the incremental diff.
- `codex/evals-cumulative` is the moving branch used for manual local testing and always points to the latest
  accepted stack tip.
- Child PRs must not merge before their parents.
- After a parent merges, retarget the child to updated `main`, reconcile the stack, update the cumulative branch, and
  provide the exact SHA for retesting.
- Do not force-push after manual acceptance without explicitly recording the new SHA and repeating the acceptance
  checklist.

## Contract for every PR

Every PR must contain:

1. One user-visible or operator-visible capability.
2. One canonical owner and execution path.
3. A local startup command and manual acceptance checklist.
4. Focused automated tests for meaningful production behavior.
5. Explicit deferred behavior and known limitations.
6. Migration, rollback, and extension-composition impact where applicable.
7. No unresolved known failures in the affected verification gate.

Tests are evaluated by the AgentFlow test charter: keep, strengthen, consolidate, delete, or add. Every retained test
must state the production failure it detects. Do not add tests for prompt copy, mock activity, implementation details,
or redundant registration/constant existence.

## Stages

### Stage 0: Baseline and scope gate

No implementation work. Establish the requirement matrix, current `main` baseline, and exact Phase 0 boundary.

Resolve whether Phase 0 means only reusable eval foundations or must already execute and persist a complete eval turn.
The plan currently assigns run coordination, reservations, judgments, and reporting to Phase 1 while also requiring a
worker turn with evidence and usage at the Phase 0 exit.

### PR 1: One local, database-backed eval read

Start from current `main`.

- Reconcile the eval plan and status documents.
- Use the existing `eval_datasets/local/demo_smoke.json` JSON dataset as the replay driver. Do not introduce a second
  question driver in this PR; the newer structured question/profile proposal remains deferred until it is either
  fully integrated as the sole source or removed.
- Use `wiki_launch_checklist` as the first real case. Seed its page into the existing `wiki_pages` table for the
  isolated eval actor; do not return the page from a new eval handler or process-local state store.
- Let the existing `load_wiki` registration, schema validation, `ToolExecutor`, result capture, conversation
  persistence, and response path execute unchanged. The only eval-specific tool behavior is choosing controlled data
  at the data boundary.
- Assign a server-generated UUID and persist `origin_type=experiment` on the created conversation, with no client
  control over the value. Keep experiments out of normal user-chat visibility and default listings.
- Reuse the existing local replay runner and write its result file. Add only the seed/cleanup command needed to make
  the local case repeatable and isolated.
- Remove or defer work that belongs to the future run coordinator.

Manual acceptance:

1. Start the app from a clean checkout.
2. Apply migrations and seed one uniquely identified eval wiki page.
3. Run the documented `wiki_launch_checklist` case through `/internal/evals/{agent_id}/chat`.
4. Confirm the tool call reads the seeded database row and the replay result is written.
5. Query the conversation and confirm its origin is `experiment` with a UUID origin id, not `user_chat`.
6. Confirm the seeded row can be cleaned up without touching unrelated tenant data; retain the eval conversation as evidence.
7. Confirm startup works without an extension.

### PR 2: Eval vocabulary and boundary cleanup

Rename the remaining eval-only concepts before adding more behavior. This is a mechanical, no-new-runtime-path PR that
must preserve the accepted PR1 local workflow.

- Rename remaining eval-only `fixture` and `world` implementation terms to `eval environment` and `eval session`.
- Keep each packaged environment at `eval_environments/<name>/ENVIRONMENT.json`.
- Use the concrete terms `tool call`, `tool result`, and `data update` for observable behavior.
- In an environment interaction, `data_updates` is the patch applied after a successful write; the runtime
  session's accumulated `state` is an internal implementation detail, not a second content contract.
- Remove eval-environment-specific aliases rather than carrying both vocabularies forward on this unreleased branch; keep
  `fixture` only for ordinary test fixtures.
- Do not add an eval tool handler or fake data-change mechanism. Existing tools, schemas, executor, and persistence
  remain the only execution path.

Manual acceptance: rerun the PR1 seed, local dev-bypass replay, PostgreSQL origin query, and cleanup commands with no
behavioral change.

### PR 3: Eval admission and durable turn evidence

Harden the first slice's admission and evidence contract after PR1 is manually accepted.

- Reuse existing execution services.
- Add the minimum eval admission and authorization required by the agreed contract.
- Prevent eval routes from bypassing admission.
- Expose the first user-facing `/api/v1/evals` admission and replay-list surface so the SPA can exercise the
  database-backed slice. Keep the existing `/internal/evals` route for machine-authenticated replay jobs; both routes
  must call the same chat executor.
- Assign the experiment at the server-owned execution boundary and persist it as the canonical `experiment`
  conversation origin, with an exact execution UUID as `origin_id`; callers may not spoof this value.
- Ensure normal user-chat listing, memory, and visibility paths do not treat experiments as user chats. Keep provider
  spend in the canonical usage and budget accounting; do not silently exclude experiment cost from billing. An
  origin-aware usage presentation needs an explicit product contract before it becomes another reporting path.
- Verify that the existing conversation, run, part, and LLM-usage persistence is reached for an experiment turn; do
  not create parallel eval tables or a second evidence writer for this slice.
- Do not create a parallel eval-specific agent executor.

Manual acceptance:

1. Submit one documented eval request using the configured local model/provider.
2. Confirm the tenant and policy binding used by the existing execution path; defer candidate binding until the
   experiment-run contract exists.
3. Confirm the turn completes and the existing conversation, run, message-part, and LLM-usage records are present.
4. Confirm invalid or expired authorization is rejected before model/tool execution.
5. From an authenticated local app session, submit the same question through `/api/v1/evals/{agent_id}/chat`, list it
   through `/api/v1/evals`, and open the returned conversation through the existing conversation/timeline endpoints.

Each question set carries its own optional environment binding, which is copied onto each question snapshot when a run
is created. Packaged sets get that binding from their registered content; a user-created set can select a registered
environment or leave it unset. A run can combine sets with different bindings without applying one environment to
unrelated questions.

## Audit status: verified behavior and remaining gaps

On 2026-09-24, 140 selected PostgreSQL, component, worker, report, classifier, and trace tests passed; separate real
PostgreSQL/Redis budget-race tests passed (2), as did four multi-worker claim/recovery tests on a disposable, migrated
database. Authenticated local acceptance also completed: a paid 2-question × 3-model run produced six candidate
attempts and six judge outcomes, populated the three in-scope charts, and opened attempt conversations. A separate
tool-required paid run showed one calculator call in the conversation trace. Controlled candidate/judge failures and
an individual rerun preserved earlier attempts and kept ineligible outcomes out of quality metrics. On 2026-09-24 the
Runs page was cold-loaded again after the SDK summary-parser fix; six run rows loaded without the former `questions
must be an array` error. The remaining items below are unresolved scope or deployment questions, not unrun copies of
those acceptance flows.

| Concern | Current contract | Remaining work |
|---|---|---|
| Non-AgentFlow agents | The run request resolves a registered AgentFlow agent and uses its chat executor. Arbitrary external agents are not supported in this phase. | Keep interoperability deferred until there is a concrete adapter contract. |
| Extension datasets and tenant ownership | Registered extension question sets are read-only packaged content shared across tenants. User-created sets are shared by every user of the tenant (edit and delete: creator or tenant admin); run questions are snapshots. The PostgreSQL isolation test confirms packaged content is visible in a second tenant and the original tenant's set is not. | Authenticated SPA displayed both packaged and tenant-created datasets; no ownership gap found in this pass. |
| Extension pin compatibility | The extension source imports the new public `EvaluationQuestionSetContribution` type, but `agentflow-source.lock` still pins core revision `c4379cc4e366bf398badcabee5aafaae5a956923`, where that type is not exported. Composition tests pass only when explicitly pointed at the dirty core worktree. | After the core API is merged and available at an exact SHA, update the extension pin and verify the packaged install; do not treat source-tree composition as release proof. |
| Multi-turn preset scenarios | The current run unit is one fresh conversation per question. The extension's 100 core and 15 misdirection scenarios include six multi-turn scenarios, which are therefore not imported as independent question/answer pairs. | Do not flatten those turns; add a conversation-sequence contract only if multi-turn evals are required. |
| Run cost cap | The primary local setting defaults to `AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=false`; Evals fails closed before queueing or dispatch when it is false. There is no separate per-run maximum: the existing user and tenant budget authority reserves each provider call atomically. Real local PostgreSQL/Redis tests confirm concurrent calls cannot over-reserve either a saved user cap or a shared pooled cap. One run can consume the caller's remaining monthly allowance. | Product decision remains: is the existing monthly user/tenant budget sufficient, or is a separate per-run cap required? Do not invent a cap value. |
| Failure accounting | Shared chat error categories are persisted on candidate and judge attempts. Budget-limit denial is separate from unavailable budget authority; the latter and uncertain dispatches remain `unknown` so spend is not reported as zero. Failed or unknown attempts do not count as wrong answers. Reruns append history and do not replace the latest eligible verdict. PostgreSQL/component tests cover sibling completion, candidate and judge failure, and individual reruns. | Controlled candidate/judge failures and individual reruns were exercised; backend regression tests verify ineligible outcomes do not enter quality metrics and prior attempt history remains. |
| Tool behavior | Only an exact tool name defined by the selected environment is mocked. Unmocked tools keep their original arguments and use ordinary validation and live execution; environment-specific key resolution applies only to mocked tools. Focused regression tests verify the live path receives the original argument unchanged. | The paid tool-required flow and drawer/trace comparison showed the calculator call exactly once. |
| Metrics and charts | Three charts plot accuracy among scored attempts and show judged/planned coverage. Candidate cost and tokens are means across recorded candidate executions, including reruns; run/question totals include candidate and judge conversations. Cost is read only from the durable usage ledger (provenance `usage_ledger`): exact settled charges in `llm_usage_events` for the provider attempts armed for each attempt's conversation. Tokens, latency and execution time stay on execution metrics (provenance `execution_metrics`). One per-attempt rule feeds candidate, question and run cost, so an unknown attempt, or a provider attempt that is in flight, `unknown`, or settled but not yet delivered, makes all three incomplete together; a refused dispatch is a known zero. PostgreSQL tests cover late settlement, retained holds, cent-exact totals and rerun totals. | The paid 2-question × 3-model run populated all three in-scope charts and its six attempt conversations were inspectable. The undefined fourth chart remains out of scope. |
| Permissions/admin review | Deferred by product direction for this audit. | Do not expand this scope implicitly. |
| Run and conversation storage | Runs, questions, candidate attempts, and judge attempts use evaluation tables; each agent conversation uses ordinary conversation/run/part storage with experiment origin. PostgreSQL reload tests verify attempt-to-conversation links survive reruns. | The authenticated SPA opened candidate and judge conversation details from the paid run. |
| Durable question results | `evaluation_questions` stores each run's question and expected answer; `evaluation_candidate_attempts` stores candidate answers and state; `evaluation_judge_attempts` stores verdicts and state. Both attempt rows link to ordinary conversation records. PostgreSQL reload assertions verify the question, expected answer, candidate answer, verdict, and conversation IDs; aggregates derive from these records and conversation metrics, with no duplicate result-summary table. | Persisted questions, candidate answers, verdicts, and linked conversations were visible in the run/result detail flow. |
| Reasoning configuration | Each candidate stores its reasoning setting; report tests cover provider and reasoning metadata, and the PostgreSQL rerun test verifies the setting is copied to a rerun. | The paid multi-model run rendered the candidate settings on chart points. |
| Run cancellation | `POST /api/v1/evals/runs/{run_id}/cancel` (any user of the tenant) makes a queued or running run `cancelled` at once: unstarted slots become `not_run` and are never sent; in-flight candidate and judge chats are stopped through the conversation cancellation path (tenant-scoped, so a persona-run environment chat stops too) and their worker records each outcome; completed attempts and verdicts stay. The worker stops claiming pages and closes the job; a worker restarted after a cancel only turns attempts it left `running` into `unknown`. A cancelled run is final: a repeat cancel returns it unchanged (200), completed/failed runs return 409, every rerun returns 409, and the generic `/cancel/background-task` and `/batches/{id}/cancel` routes refuse evaluation jobs. Holds follow the budget rules: unstarted slots never reserved, a call stopped mid-flight keeps its hold. PostgreSQL/Redis integration test `test_cancelled_run_stops_dispatch_keeps_results_and_survives_worker_restart`. | SDK `evals.runs.cancel` and the SPA Cancel run action ship in their own PRs. |
| Per-attempt metrics | Every candidate and judge attempt in the run detail (`GET /api/v1/evals/runs/{run_id}` and every route that returns the run) carries `metrics`, read in one SQL statement per run (no per-attempt query) from that attempt's own conversation. `cost` is the report metric envelope (`usd_total`, provenance `usage_ledger`): exact settled ledger charges, `incomplete` with a null value while the attempt is unfinished or any provider call for its conversation is unsettled, and `available` at 0 only when nothing was charged (a pre-dispatch refusal, a never-started attempt); `held_usd` is the admission hold still retained on unsettled calls (null when none) and is never a cost. `tokens` (`input`, `output`, `cached`, `reasoning`, `total = input + output`) comes from the same ledger rows and is null while spend is not settled. `execution_time` is the envelope (`seconds_total`, provenance `execution_metrics`) over the conversation's root execution rows, the source report latency and totals use. `llm_calls` counts provider calls armed for the conversation, `tool_calls` counts its active `tool_request` parts, and `started_at`/`completed_at` come from its conversation runs. PostgreSQL/Redis integration test `test_run_detail_reports_each_attempts_own_cost_time_tokens_and_tool_calls`. | SDK types and the SPA Results columns ship in their own PRs. |
| Worker and concurrency | Evaluation work uses durable `batch_jobs`, claim-generation fencing, shared process-wide worker capacity (20 background tasks by default), and pages of up to 4 evaluation attempts. The shared LiteLLM service caps concurrent provider calls at 30 per process. Optional Redis-backed per-tenant/user RPM limits are cross-replica, but default to disabled. Selected PostgreSQL tests pass: two workers racing one job produce one claim; stale claims cannot mutate recovered jobs; eval fan-out stays at its configured bound; concurrent real Redis/PG reservations obey user/shared caps. | The deployment replica/task maximum and whether shared RPM limits are enabled there remain unverified, so no cluster-wide request ceiling is proven. Keep the existing queue and per-process gates; configure the existing shared RPM limit to a provider-safe value if measured replica scaling requires it. Do not add a distributed semaphore without a demonstrated need. |

### PR 4: Interaction capture and evidence

Make tool interactions observable and reviewable.

- Use one interaction policy and one capture path.
- Capture exact tool identity, call identity, arguments, result, and evidence.
- Leave tool lookup, schema validation, authorization, and execution to the ordinary AgentFlow tool path; do not add
  an eval-only tool catalog or dispatch fallback.
- Assert meaningful persisted postconditions instead of mock calls.

Manual acceptance:

1. Run the eval with an allowed read operation.
2. Inspect the captured operation and evidence.
3. Attempt a tool call denied by the ordinary AgentFlow authorization path and confirm the tool implementation does not run.
4. Confirm evidence is tied to the correct turn/session.

### PR 5: Durable file-data mutation and recovery

Move the file pilot onto one durable eval-session/data-update path.

- Reuse existing session, transaction, and locking patterns.
- Remove or isolate the process-local legacy dispatcher.
- Define effect ownership, idempotency, and recovery behavior.
- Prove tenant/eval-environment isolation.

Manual acceptance:

1. Run an eval data update through the app.
2. Confirm durable updated state.
3. Repeat the same effect and verify defined idempotency behavior.
4. Restart the app and confirm eval-session recovery.
5. Confirm another tenant/eval-environment cannot observe the data update.

### PR 6: Core/extension composition

Keep generic eval primitives in core and move customer-specific behavior into the extension.

- Register extension contributions through the public contribution seam.
- Move Syncly-specific GraphQL operations and environment mappings out of core.
- Remove duplicate core/extension bridges.
- Pin the extension to the exact compatible core SHA.
- Preserve historical migrations and reconcile persisted ownership/state.

Manual acceptance:

1. Run core with no extension.
2. Run the composed app with the extension.
3. Confirm generic eval environments work in both configurations.
4. Confirm Syncly-specific eval environments work only in the composed configuration.
5. Confirm startup, discovery, routes, and migrations work in both.

### PR 7: Test deletion and consolidation

After the runtime paths are canonical, reduce eval-related test debt by vertical: content, authorization,
tool interactions, data updates, and extension composition.

- Delete cosmetic, tautological, redundant, mock-self-confirming, and implementation-coupled tests.
- Strengthen tests that permit materially broken behavior.
- Keep distinct persistence, authorization, concurrency, rollback, cancellation, and composition contracts.
- Prove critical retained tests with targeted mutation where practical.

Manual acceptance is a rerun of every prior local workflow with no behavior change.

### PR 8: Final simplification pass

Review the cumulative stack for duplicate registries, inconsistent names, one-call-site helpers, normalization and
fallback paths, compatibility code without a supported consumer, oversized incohesive modules, and reimplemented
AgentFlow behavior.

This PR should primarily delete or consolidate code. It must preserve all accepted manual workflows.

### Phase 1 scope: durable evaluation run matrix

The durable evaluation run matrix is approved as the first Phase 1 slice. Remaining Phase 0 live-acceptance gaps are
tracked above; they do not change the ownership or data contracts below. Keep the implementation within this slice:

- An evaluation run owns one or more questions.
- Each new question includes the prompt and a required expected answer; historical rows created before this contract
  may retain a null expected answer rather than receiving invented content, and those questions are not sent to the judge.
- Each run selects one agent and one or more model candidates; each question owns one candidate attempt for each
  selected model.
- Each candidate attempt records the selected agent and model, then points to the existing AgentFlow conversation
  created by the ordinary chat executor with that model override.
- The first slice runs one attempt per question-model pair, with bounded concurrency across the complete matrix and
  no arbitrary question-count or candidate-count limit. Work executes in bounded pages. `candidate_position` preserves
  the selected model order within each question; completion order must not change persisted question or candidate order.
- The Agent Lab editor accepts one agent, multiple model candidates, and multiple question/expected-answer pairs in
  one run, then sends the same structured question and model arrays the API persists.
- Each candidate attempt starts with one judge attempt. The judge is a private, tool-free registered AgentFlow agent
  using the ordinary chat executor and strict JSON output; its conversation is also persisted as an experiment
  conversation and its `{verdict, reason}` result is stored beside the candidate attempt. Explicit candidate and judge
  reruns append numbered attempts; the run request does not schedule a fixed number of automatic repeats.
- Candidate execution and judging remain separate outcomes. A completed candidate with a failed or malformed judge is
  retained and exposed as an incomplete judgment; the run does not report success when any required judge fails.
- Automatic N-attempt scheduling and alternative aggregation across repeats remain future work. Manual reruns preserve
  prior attempt history and the last eligible verdict. A Results-page question rerun appends one new candidate and judge
  attempt for every original model slot for that question, then submits them together as one durable job.

The judge is a normal registered AgentFlow agent. It will consume one candidate attempt at a time; a later slice may
create multiple judge attempts for the same question-model attempt without changing the candidate conversation path.

## Verification layers

- Focused unit tests for pure validators and local state transitions.
- Component tests for in-process collaboration.
- Integration tests for PostgreSQL, persistence, locking, and recovery.
- API tests for authentication, authorization, request/response, and failure contracts.
- One small local app smoke flow per PR.
- Core zero-extension and composed extension verification before the boundary PR is accepted.
- Local, CI, composed, and live-provider evidence reported separately.

## Current reference checkpoints

- Core `main`: `5a5f4779c9daa8ac328353d60be464c85dd7185f`
- Existing eval checkpoint: `d18705a8d7edb20e276c9dc9b6118cac3d64c727`
- Original eval checkout: `5f4a21fc2e18fadcaffe00af697ee907eba2cefe`
- Paired extension: `ce656447da1d3ddc7fbfee4c7729619e69f50e66`
