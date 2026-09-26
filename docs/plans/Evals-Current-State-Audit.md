# AgentFlow Evals: current-state audit

**Snapshot date:** 2026-09-26  
**Purpose:** Separate shipped-or-in-progress implementation from verified behavior, intentional scope changes, and remaining work. This is an audit and planning document, not a release-readiness sign-off.

## Executive summary

The current product direction is much narrower and clearer than the original platform proposal: an authenticated user selects one AgentFlow agent, one or more model/reasoning configurations, and one or more saved question sets; AgentFlow runs each question against each model, judges each candidate answer, and shows the resulting attempts, conversations, and report in Agent Lab.

The implementation has real product scaffolding across core, the TypeScript SDK, `agentflow-ui`, `snc-spa`, and the Syncly extension. The run matrix, persisted answers/verdicts, three report charts, reruns, error accounting, and worker ownership have meaningful database/component and local-browser/provider evidence recorded in the current execution plan. But this is not yet a clean, shippable stack: **the relevant PR chains remain open; several roots or package PRs are blocked or failing checks; local worktrees contain uncommitted edits; the extension consumes a core contribution type absent from its pinned core SHA; mixed live-plus-mocked tools have not been demonstrated by a recorded end-to-end acceptance; and deployment-wide worker capacity is not established.**

The most important design choice to make before broad paid testing is the spend boundary. Today evaluation admission requires normal user and tenant budget enforcement, but there is no independent per-run maximum. One evaluation can consume the caller's remaining applicable budget. A UI display rounded to cents is not a spend cap.

## Evidence boundary

- The original product requirements and Phase 0 plan were read from the immutable checkpoint `d18705a8d7edb20e276c9dc9b6118cac3d64c727`; links are in the [plans index](README.md).
- The current core worktree is `codex/evals-runtime-policy` at `b7fca5d9f` and is dirty. The paired SPA (`856b9b1b1`), UI (`275f3e9`), SDK (`28b9129`), and extension (`91c8d24`) worktrees are also dirty. These include the user's ongoing changes; they were preserved. A dirty worktree is not the same thing as a pushed PR revision.
- Open-PR state was queried from GitHub on 2026-09-26. The tables below are a snapshot; checks, review state, and base branches can change.
- The existing [cumulative execution plan](Evals-Rebuild-Execution-Stack.md) records the selected PostgreSQL/Redis, worker, paid-run, and browser acceptance results. **Those runs were not repeated for this docs pass.** A recorded prior result is evidence of that run, not a claim that every current dirty edit was tested against it.
- No tests, paid runs, commits, pushes, or PR mutations were performed for this audit.

## What the current implementation is

| Area | Current direction / evidence in the worktree | Status and important limit |
|---|---|---|
| Run unit | One run contains ordered question snapshots and one or more model candidates. Each question/model slot creates candidate and judge attempts. | This is an AgentFlow-agent model-comparison MVP, not arbitrary agent-variant search. Candidate count and question count are not product-capped; work is paged/bounded operationally. |
| Questions and datasets | Reusable question sets carry prompts and expected answers. Runs copy the selected question content so later edits do not rewrite the old run. Packaged content is contributed by core or an extension; user-created sets are stored in the tenant DB. | The extension's source pin is stale for its new question-set contribution import; its current source is not proven installable from the pinned release. Legacy multi-turn examples are skipped by the current standalone-question importer, not converted into independent prompts. |
| Candidate execution | A selected AgentFlow agent runs through the ordinary chat/execution path with a per-candidate model and reasoning override; the saved agent is not cloned or modified. Candidate conversations use ordinary conversation/run/part persistence with experiment origin. | Third-party/non-AgentFlow candidates are not supported. A full immutable snapshot of all prompts, tools, dependencies, and source identity—the original PRD's reproducibility bar—is not established by the current MVP. |
| Judge | A private, registered, tool-free AgentFlow judge reviews each candidate attempt, receives the question, expected answer, candidate response and trace, and returns a structured verdict. Judge attempts have their own conversation and persisted result. | This intentionally differs from the PRD's bounded scoring service that is not a full agent lifecycle. The user's later direction chose an existing AgentFlow agent to maximize reuse. Candidate and judge attempts remain separate failures; repeated automatic N-judging is not implemented. |
| Tool behavior | The ordinary tool registry/schema/executor remains canonical. An exact tool name defined by the selected question's eval environment is mocked; a tool not defined there executes through the real tool path with ordinary credentials, authorization, and side effects. | This intentionally reverses the original fail-closed “all required tools must be bound” design. An eval environment is not a network or side-effect sandbox. No recorded browser/API acceptance yet proves one turn successfully uses both a real tool and a mocked tool, with each call persisted once. |
| Failure and rerun | Candidate/judge state and shared chat error categories are persisted. Failed/unknown attempts are not scored as wrong answers. Reruns append new attempt history; individual candidate, judge, and question reruns have separate routes. | Existing plan records controlled failure/rerun verification. The final product acceptance should still use the UI to verify a failed sibling does not block other slots, an ineligible result does not move accuracy, and rerun does not overwrite history. |
| Metrics and reports | The core report service returns candidate, question, and run metrics with explicit availability/completeness. Candidate reports include conditional accuracy, planned-task success/coverage, cost, time, and token measures; total run/question cost and time are also represented. | Definitions matter: chart accuracy is among judged/scored attempts; coverage is shown separately. Candidate execution metrics and run totals have different denominators and include rerun work according to the current report contract. Unknown cost must remain incomplete, never be silently shown as zero. |
| Charts | The UI package reuses its `AFScatterPlotSurface`; the current Evals view has accuracy-vs-cost, accuracy-vs-latency, and accuracy-vs-tokens. Provider is encoded by color, reasoning setting by marker shape, with accessible point labels/tooltips. | These are within-run candidate comparisons, not a cross-run model leaderboard. The chart view does not render a provider/marker legend, so the visual mapping is not self-explanatory without hover/focus. The SPA explicitly hides quality history, but the reusable UI component defaults that optional section on for other hosts. The fourth/history chart remains out of scope. The Cloudflare Pareto frontier has not been carried over. |
| Worker and cost | Evals use durable `batch_jobs`, fenced claims, bounded pages/fan-out and the shared worker/provider concurrency controls. The endpoint rejects new eval work if normal budget enforcement is disabled. | No distinct per-run spend ceiling exists. Per-process limits multiply with replica count; deployed replica/task maxima and whether shared RPM limits are enabled were not verified, so no fleet-wide capacity guarantee is established. |
| Tenant/extension data | The agreed contract is that Syncly's packaged defaults are read-only and visible across tenants, while a tenant's own saved question sets belong only to that tenant. Runs snapshot selected questions. | Database isolation evidence is recorded in the execution plan. Shipping still requires a compatible exact core pin, built package, and composed extension verification—not only importing the dirty source tree. |
| UI / SDK ownership | The reusable question-set/report pieces live in AgentFlow UI and typed evaluation resources in the SDK; `snc-spa` owns the route, host auth, theme, and app integration. | These are separate open PR chains and have dirty local edits. Do not describe package work as merged or reusable by other hosts until the corresponding PRs and compatible release pins land. |
| Access | Current endpoints require an authenticated user and budget context; runs and question sets are owner/tenant scoped in the current storage model. | The broader admin, reviewer grant, and deployment-specific permission matrix was explicitly deferred by the user. This audit does not claim authorization review complete. |

Relevant implementation entry points in the current core worktree include [eval endpoints](../../app/endpoints/evals.py), [run persistence and report service](../../framework/services/evaluation_run_service.py), [environment tool dispatcher](../../framework/evals/dispatcher.py), [packaged question-set loader](../../framework/evals/question_sets.py), [dataset importer](../../framework/evals/datasets.py), and [cumulative execution plan](Evals-Rebuild-Execution-Stack.md). The current UI implementation is [AFEvaluationAnalytics](https://github.com/esconsulting-io/agentflow-ui/blob/codex/evals-question-set-import-ui/src/react/evals/AFEvaluationAnalytics/AFEvaluationAnalytics.tsx), mounted by the SPA's [AgentEvaluationsPage](https://github.com/SynclyUS/snc-spa/blob/codex/evals-run-totals/src/features/agentflow/pages/AgentEvaluationsPage.vue). Those branch links are navigation aids; inspect the current PR diff before assuming they reflect the dirty worktree.

## Comparison to the original PRD and Phase 0 plan

The immutable source documents are the [original PRD](https://github.com/esconsulting-io/agentflow/blob/d18705a8d7edb20e276c9dc9b6118cac3d64c727/docs/plans/AgentFlow-Evals-PRD.md) and [Phase 0 plan](https://github.com/esconsulting-io/agentflow/blob/d18705a8d7edb20e276c9dc9b6118cac3d64c727/docs/plans/Evals-Phase-0-Plan.md). The PRD is a broad multi-phase target, not an accurate definition of today's MVP. The following changes were user-directed or explicitly deferred; they are not accidental drift:

| Original direction | Current agreed choice | Audit disposition |
|---|---|---|
| Any harness can be evaluated through a public adapter; a second harness is the proof of neutrality. | Start with AgentFlow agents and model overrides. | External candidates remain a future adapter project; do not advertise harness neutrality yet. |
| Fail closed unless every advertised tool has an execution-specific mock binding. | Tools named in the selected eval environment are mocked; all other tools stay live through the normal executor. | Treat as a deliberate behavior change with an explicit side-effect warning and mixed-tool E2E test. This does not provide sandbox isolation. |
| A bounded structured scoring service, not a full agent, is the Phase 1 judge. | Use an additional existing, private AgentFlow agent per candidate attempt. | Deliberate reuse choice. Revisit only if full agent lifecycle causes a concrete cost, reliability, or configuration problem. |
| Full reproducibility pins the effective candidate/dependency graph and source build. | Persist selected agent/model/reasoning and question snapshots for the current workflow. | A narrower MVP contract. Source/dependency reproducibility remains a release and future comparison limitation. |
| Dedicated authorization matrix, synthetic identity scopes, reviewer grants, retention and admin flows. | Authenticated owner-driven local product first; broader permissions/admin review deferred. | Deferred by user, not verified as unnecessary. Must be reviewed before multi-user/shared evaluator access expands. |
| Run-level maximum cost and proven provider exposure bounds. | Reuse existing user/tenant budget authority; no separately chosen per-run cap. | Product decision still open. Existing monthly budget enforcement is not equivalent to a per-run cap. |
| Durable world/session semantics and fail-closed recovery gates before admission. | Durable eval environment sessions and the existing batch job/claim owners are the chosen direction. | Selected integration tests exist; deployment-wide capacity, crash points, and cross-replica recovery need the exact checks in the next-work plan. |
| Broader chart suite: cost/latency/tokens scatter, score history, comparison cohorts and later richer analysis. | Ship three within-run scatters; defer the fourth chart/history until its question and denominator are defined. | Agreed scope reduction. Do not add a placeholder history panel as if that fulfills the fourth chart. |
| Python and TypeScript SDK parity plus deterministic OpenAPI versioning. | Current user-visible SPA uses the TypeScript SDK; other hosts should consume reusable AgentFlow UI/SDK contracts. | TypeScript eval resource work is in an open stack. No claim of Python SDK parity or complete published compatibility matrix. |
| “World”, “fixture world”, specialized eval handlers/state-change machinery. | Use clear “eval environment/session”, and reuse production tool creation/execution; define only tools to mock. | The principle is right. Audit remaining code for duplicate registries/dispatch and durable-state complexity during implementation review. |

The original Phase 0 document is itself not the implementation checklist now. It intentionally defers the run coordinator and UI, while the later user-approved MVP brings those forward. Conversely, several original safeguards—especially exact release compatibility, immutable source snapshots, per-run spend exposure and deployment capacity—must not be treated as completed merely because the current UI flow works.

## Former Cloudflare implementation

The old dashboard was moved from the AgentFlow repository to the separate [agentflow-evals repository](https://github.com/esconsulting-io/agentflow-evals) by [PR #775](https://github.com/esconsulting-io/agentflow/pull/775); its in-repo dashboard was first colocated by [PR #752](https://github.com/esconsulting-io/agentflow/pull/752). The original deployment used a Cloudflare Worker, D1, R2, a React dashboard, and a separate Python/GitHub Actions evaluation pipeline. It had useful tested product ideas, but also separate storage/auth/execution ownership and public read routes at the Worker layer; the replacement goal was to move the product onto AgentFlow's tenant, execution, budget, and UI/SDK boundaries—not to port its entire dashboard.

The old [ModelPerformanceCharts](https://github.com/esconsulting-io/agentflow-evals/blob/main/src/components/model-performance-charts.tsx) is the source of the provider/reasoning visual encoding: provider/model family color, reasoning-level marker shape, hover details, and three pass-rate scatter plots (cost, latency, tokens). It connected a Pareto frontier and selected the latest full run per model/reasoning combination. Its [run detail](https://github.com/esconsulting-io/agentflow-evals/blob/main/src/pages/run-detail.tsx) also had score/trace details and run-level summaries.

The current implementation already reuses the key visual encoding through AgentFlow UI's existing scatter surface, with a current-run candidate cohort and explicit judged coverage. That is a better match to the present run-level UI. It deliberately does **not** copy the old latest-run selection or Pareto algorithm, which would require a comparable cross-run cohort and stable run/configuration semantics. The old model-family palette and current provider palette are not identical taxonomies; do not claim exact parity. The current chart code assigns provider colors in first-seen order and does not render a legend; if colors are expected to identify a provider consistently across runs, define a stable mapping and expose it. Also keep the package's optional quality-history panel disabled by default until that feature is actually scoped. A useful future exercise is to compare chart behavior with real cross-provider and reasoning combinations, not to import the old chart code or storage model wholesale.

## Current PR stack — live GitHub snapshot

All links below were checked on 2026-09-26. PR state is live but time-sensitive. “CLEAN” means GitHub's merge-state snapshot for that PR only; it does not mean its parent is mergeable or that the whole stack is ready. Head/base show the incremental stacking relationship.

### AgentFlow core

| PR | Head → base | Title / snapshot |
|---|---|---|
| [#1530](https://github.com/esconsulting-io/agentflow/pull/1530) | `codex/agent-lab-candidate-responses-review` → `main` | Refactor Agent Lab candidate response persistence and debug capture — open, blocked, review required; upstream prerequisite. |
| [#1532](https://github.com/esconsulting-io/agentflow/pull/1532) | `codex/evals-rebuild-01` → `codex/agent-lab-candidate-responses-review` | Run database-backed local eval turns — open, clean. |
| [#1533](https://github.com/esconsulting-io/agentflow/pull/1533) | `codex/evals-rebuild-02` → `codex/evals-rebuild-01` | Use clear environment terminology — open, unstable; one failing and one cancelled check at snapshot. |
| [#1534](https://github.com/esconsulting-io/agentflow/pull/1534) | `codex/evals-rebuild-03` → `codex/evals-rebuild-02` | Use experiment conversation origin — open, clean. |
| [#1535](https://github.com/esconsulting-io/agentflow/pull/1535) | `codex/evals-rebuild-04` → `codex/evals-rebuild-03` | Add authenticated evaluation surface — open, clean. |
| [#1542](https://github.com/esconsulting-io/agentflow/pull/1542) | `codex/evals-rebuild-05` → `codex/evals-rebuild-04` | Persist multi-agent evaluation runs — open, clean. |
| [#1543](https://github.com/esconsulting-io/agentflow/pull/1543) | `codex/evals-rebuild-06` → `codex/evals-rebuild-05` | Bound concurrent candidate execution — open, clean. |
| [#1544](https://github.com/esconsulting-io/agentflow/pull/1544) | `codex/evals-rebuild-07` → `codex/evals-rebuild-06` | Persist expected answers — open, clean. |
| [#1545](https://github.com/esconsulting-io/agentflow/pull/1545) | `codex/evals-rebuild-08` → `codex/evals-rebuild-07` | Cover multi-question matrix — open, clean. |
| [#1547](https://github.com/esconsulting-io/agentflow/pull/1547) | `codex/evals-rebuild-09` → `codex/evals-rebuild-08` | Compare model candidates for one agent — open, clean. |
| [#1549](https://github.com/esconsulting-io/agentflow/pull/1549) | `codex/evals-rebuild-10` → `codex/evals-rebuild-09` | Add LLM judge attempts — open, clean. |
| [#1554](https://github.com/esconsulting-io/agentflow/pull/1554) | `codex/evals-question-sets` → `codex/evals-rebuild-10` | Add reusable question sets — open, clean. |
| [#1558](https://github.com/esconsulting-io/agentflow/pull/1558) | `codex/evals-reports` → `codex/evals-question-sets` | Add run analytics report — open, clean. |
| [#1566](https://github.com/esconsulting-io/agentflow/pull/1566) | `codex/evals-question-set-import` → `codex/evals-reports` | Import question sets and run multiple sets — open, clean. |
| [#1571](https://github.com/esconsulting-io/agentflow/pull/1571) | `codex/evals-async-failure-accounting` → `codex/evals-question-set-import` | Make runs resumable and failure-aware — open, clean. |
| [#1573](https://github.com/esconsulting-io/agentflow/pull/1573) | `codex/evals-worker-accounting-hardening` → `codex/evals-async-failure-accounting` | Harden evaluation timeout cancellation — open, clean. |
| [#1574](https://github.com/esconsulting-io/agentflow/pull/1574) | `codex/evals-fleet-admission` → `codex/evals-worker-accounting-hardening` | Harden evaluation worker admission and observability — open, clean; three checks succeeded at snapshot. |

### Syncly SPA

| PR | Head → base | Title / snapshot |
|---|---|---|
| [#3334](https://github.com/SynclyUS/snc-spa/pull/3334) | `feature/evals-mvp-ui` → `main` | Add evaluations MVP surface — open, blocked, review required; 14 checks succeeded at snapshot. |
| [#3336](https://github.com/SynclyUS/snc-spa/pull/3336) | `feature/evals-run-metadata` → `feature/evals-mvp-ui` | Identify evaluation runs — open, clean. |
| [#3337](https://github.com/SynclyUS/snc-spa/pull/3337) | `feature/evals-run-matrix` → `feature/evals-run-metadata` | Run across selected agents (later narrowed to one agent, several models) — open, clean. |
| [#3338](https://github.com/SynclyUS/snc-spa/pull/3338) | `feature/evals-question-contract` → `feature/evals-run-matrix` | Add expected-answer field — open, clean. |
| [#3339](https://github.com/SynclyUS/snc-spa/pull/3339) | `feature/evals-multi-question` → `feature/evals-question-contract` | Add multi-question editor — open, clean. |
| [#3340](https://github.com/SynclyUS/snc-spa/pull/3340) | `feature/evals-model-candidates` → `feature/evals-multi-question` | Select model candidates in Agent Lab — open, clean. |
| [#3341](https://github.com/SynclyUS/snc-spa/pull/3341) | `feature/evals-llm-judge` → `feature/evals-model-candidates` | Show judge results — open, clean. |
| [#3342](https://github.com/SynclyUS/snc-spa/pull/3342) | `feature/evals-question-sets` → `feature/evals-llm-judge` | Use shared evaluation question sets — open, draft, clean. |
| [#3343](https://github.com/SynclyUS/snc-spa/pull/3343) | `feature/evals-tabs-and-timeout` → `feature/evals-question-sets` | Add evaluation tabs — open, clean. |
| [#3344](https://github.com/SynclyUS/snc-spa/pull/3344) | `feature/evals-charts` → `feature/evals-tabs-and-timeout` | Render evaluation analytics — open, clean. |
| [#3349](https://github.com/SynclyUS/snc-spa/pull/3349) | `feature/evals-e2e-agent-picker` → `feature/evals-charts` | Load eval agents from Lab candidates — open, clean. |
| [#3350](https://github.com/SynclyUS/snc-spa/pull/3350) | `feature/evals-question-set-multi-select` → `feature/evals-e2e-agent-picker` | Run across multiple question sets — open, clean. |
| [#3357](https://github.com/SynclyUS/snc-spa/pull/3357) | `codex/evals-run-idempotency-ui` → `feature/evals-question-set-multi-select` | Rerun individual candidate attempts — open, clean. |
| [#3358](https://github.com/SynclyUS/snc-spa/pull/3358) | `codex/evals-run-totals` → `codex/evals-run-idempotency-ui` | Show run totals and rerun questions — open, clean; three checks succeeded at snapshot. |

### Reusable UI and TypeScript SDK

| PR | Repository / head → base | Title / snapshot |
|---|---|---|
| [UI #197](https://github.com/esconsulting-io/agentflow-ui/pull/197) | `agentflow-ui`, `codex/evals-question-sets-ui` → `main` | Add evaluation question-set editor — open draft; dirty merge state and three failed checks at snapshot. |
| [UI #198](https://github.com/esconsulting-io/agentflow-ui/pull/198) | `agentflow-ui`, `codex/evals-reports-ui` → `codex/evals-question-sets-ui` | Add analytics charts — open, unstable. |
| [UI #199](https://github.com/esconsulting-io/agentflow-ui/pull/199) | `agentflow-ui`, `codex/evals-question-set-import-ui` → `codex/evals-reports-ui` | Select multiple question sets — open, unstable; three failures at snapshot. |
| [SDK #127](https://github.com/esconsulting-io/agentflow-typescript-sdk/pull/127) | `agentflow-typescript-sdk`, `codex/evals-question-sets-sdk` → `main` | Add question-set resources — open, blocked, review required; six checks succeeded. |
| [SDK #128](https://github.com/esconsulting-io/agentflow-typescript-sdk/pull/128) | `agentflow-typescript-sdk`, `codex/evals-reports-sdk` → `codex/evals-question-sets-sdk` | Expose run reports — open, clean. |
| [SDK #129](https://github.com/esconsulting-io/agentflow-typescript-sdk/pull/129) | `agentflow-typescript-sdk`, `codex/evals-question-set-import-sdk` → `codex/evals-reports-sdk` | Support multiple question sets per run — open, clean. |

### Syncly extension

There is no matching open eval PR in `SynclyUS/agentflow-extensions` at this snapshot, and its dirty local branch `codex/evals-runtime-policy` at `91c8d24` is not present on the GitHub remote. That local source adds three packaged question sets and imports `EvaluationQuestionSetContribution`. Its local `agentflow-source.lock` is pinned to `c4379cc4e366bf398badcabee5aafaae5a956923`; the pinned [core extension contract](https://github.com/esconsulting-io/agentflow/blob/c4379cc4e366bf398badcabee5aafaae5a956923/framework/extensions/contracts.py) does not export the imported type. Therefore source-tree tests pointed at dirty core do not prove a clean pinned install or a shippable composed image. This is a concrete release blocker, not a hypothetical concern.

### Stack assessment

The work is split into 37 currently open feature/prerequisite PRs across four repos, plus the unsubmitted extension worktree. The roots are not all ready: core #1530 is blocked; core #1533 has failed/cancelled checks; SPA #3334 is blocked; UI #197 is draft/dirty with failed checks; SDK #127 is blocked on review. Several leaf PRs have green checks but inherit unmerged bases. Reconcile and retarget only in dependency order; a green leaf does not make the full product stack mergeable. Local dirty edits must be compared to each PR head before publishing or asking the user to test a new cumulative SHA.

## What still needs proof or a decision

1. **Exact extension install and dataset ownership:** update the core compatibility pin only after the public contribution contract lands; build/install the extension against that SHA; verify defaults visible read-only across two tenants and tenant-authored sets invisible across them.
2. **Mixed tools in one real conversation:** exercise one safe live read and one explicitly mocked operation; show both results in the candidate's persisted trace and conversation UI exactly once; verify the mock made no real external call and the live call retained production authorization/arguments.
3. **Spend boundary:** choose whether user/tenant monthly budget is enough or add a run-level cap. Until decided, preflight must make clear that a run can consume the remaining budget; don't treat cents formatting as a cap.
4. **Error taxonomy at the product boundary:** the shared classifier recognizes distinct request rejection, provider auth/payment/rate-limit/timeout/unavailable/network, budget-limit versus budget-authority unavailable, and tool errors. Confirm the UI and report preserve the distinction and that a category is not misused to infer “definitely no provider charge” after an ambiguous dispatch.
5. **Failure isolation through the SPA:** candidate failure, judge failure, timeout/network ambiguity, malformed judge output, and a controlled request rejection; siblings continue; only eligible verdicts affect accuracy; uncertain cost remains incomplete; a rerun appends a new attempt and leaves previous history intact.
6. **Worker fleet bound/recovery:** prove actual deployed worker replicas, per-process task limits, provider-call limits, and shared-RPM configuration together. Simulate two workers, stale lease/claim, cancellation, crash/restart, and partial provider outcome. A process-local cap alone is not a cluster-wide bound.
7. **Multi-turn presets:** the existing importer intentionally imports standalone answered turns and excludes sequences. Decide whether to author multi-turn data now; never split contextual steps into unrelated questions.
8. **Auth/admin review:** deferred by explicit user direction. Before sharing runs with broader tenant roles or adding reviewers, define who can list, launch, rerun, view candidate/judge conversations, manage sets, and revoke access.
9. **Five-provider paid acceptance:** the prior plan records a successful 2-question × 3-model run, but that does not establish the requested OpenAI, Anthropic, xAI/Grok, Gemini, and OpenRouter OSS provider matrix or three distinct tool classes. Run only after budget/safety gates, using a fixed judge and one clearly chosen model per provider.
10. **Cross-run analytics:** today's charts answer candidate tradeoffs within a run. Cross-run quality history, comparable cohorts, Pareto frontiers and fourth-chart semantics are not settled; don't add them until run/config/question comparability and desired decision are defined.
