# Evals Rebuild: Cumulative PR Execution Plan

## Purpose

Rebuild the first eval slice from current `main` in small, reviewable, locally runnable stages. Each stage must
leave the application in a concrete state that can be exercised manually, while the cumulative branch preserves all
previously accepted behavior.

The existing `codex/evals-phase-0-latest` checkpoint is a source of candidate implementation and design evidence,
not the base of the new PR stack. It is intentionally not submitted as one large PR.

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

The first user-facing route does not accept an arbitrary eval-environment selector. Imported question sets carry a
server-owned environment binding from the registered dataset catalog, and that binding is copied onto each question
snapshot when a run is created. User-created question sets remain on the ordinary chat path. This lets one run safely
combine sets from different environments without applying one environment to unrelated questions.

### PR 4: Interaction capture and evidence

Make tool interactions observable and reviewable.

- Use one interaction policy and one capture path.
- Capture exact tool identity, call identity, arguments, result, and evidence.
- Reject unknown tools and malformed arguments at the boundary.
- Assert meaningful persisted postconditions instead of mock calls.

Manual acceptance:

1. Run the eval with an allowed read operation.
2. Inspect the captured operation and evidence.
3. Attempt an unauthorized interaction and confirm no external side effect occurs.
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

### Phase 1 decision gate

Do not implement run/slot coordination, reservations, scoring, reporting, or starter-bank breadth until the Phase 0
boundary is accepted. If those capabilities are required for the first usable slice, add only the minimum durable
model needed and update this plan before coding.

The first approved Phase 1 slice is the durable evaluation run matrix. It is intentionally narrower than a full
coordinator:

- An evaluation run owns one or more questions.
- Each new question includes the prompt and a required expected answer; historical rows created before this contract
  may retain a null expected answer rather than receiving invented content.
- Each run selects one agent and one or more model candidates; each question owns one candidate attempt for each
  selected model.
- Each candidate attempt records the selected agent and model, then points to the existing AgentFlow conversation
  created by the ordinary chat executor with that model override.
- The first slice runs one attempt per question-model pair, with bounded concurrency across the complete matrix and
  a bounded matrix size. `candidate_position` preserves the selected model order within each question; completion
  order must not change persisted question or candidate order.
- The Agent Lab editor accepts one agent, multiple model candidates, and multiple question/expected-answer pairs in
  one run, then sends the same structured question and model arrays the API persists.
- Each candidate attempt owns one judge attempt in this slice. The judge is a private, tool-free registered AgentFlow
  agent using the ordinary chat executor and strict JSON output; its conversation is also persisted as an experiment
  conversation and its `{verdict, reason}` result is stored beside the candidate attempt.
- Candidate execution and judging remain separate outcomes. A completed candidate with a failed or malformed judge is
  retained and exposed as an incomplete judgment; the run does not report success when any required judge fails.
- Repeated candidate attempts, multiple judge attempts, scoring, aggregation, and background recovery remain deferred
  until this candidate-and-judge path is accepted. The judge-attempt child table already carries `attempt_number` so
  that later repeats do not require changing the candidate conversation contract.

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
