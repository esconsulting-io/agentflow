# Continue from the accepted evaluation run UI

## Context

On December 15, 2026, the product owner accepted one version of the evaluation run UI as the version to keep developing. Local copies had diverged from the deployed app, so the accepted version needs a written record.

## Decision

Continue developing the existing `/lab/evals?run=:runId` route, registered as `evaluationRun` in `src/lib/routed-views.ts`, with these owners in `src/components/lab/evaluations/`:

- `EvaluationsWorkspace.vue` and `EvaluationResults.vue`: run workspace, Overview / Questions / Settings tabs, and answer and candidate review flows.
- `EvaluationComparison.vue`: model performance and candidate quick view together in one card, with a passive divider.
- `EvaluationLeaderboard.vue` and `EvaluationAttemptMatrix.vue`: leaderboard and Every attempt, sharing model labels and reasoning effort through `candidateIdentity` in `evaluation-format.ts`.
- `EvaluationQuestionResults.vue`: shared question/attempt collection for run-wide and candidate-scoped review, including grouped questions and URL-backed answer selection.
- `EvaluationWorkspaceLayout.vue`, `EvaluationWorkspaceCompanion.vue`, and `EvaluationAnswerWorkspace.vue`: the existing companion review layout.

The open answer's row keeps a visible selected fill while focus moves into the answer panel. Opening another answer moves selection; closing the answer clears selection. Acorn owns that fill; the app supplies `aria-selected` from its answer state.

Extend these routed components and their shared paths for future evaluation run changes. Keep the route registry and generated app map current when their behavior changes.

## Consequences

The accepted layout, shared model labels, card divider and answer selection are in the app. One part waits for Acorn: in 0.87.104 the selected row has the same light fill as a focused row. [Acorn PR #849](https://github.com/esconsulting-io/agentflow-ui-neutral/pull/849) gives it the stronger pressed background and first ships in 0.87.105. Adopt it through the normal Acorn release procedure, then add `selectedRowStyle: 'acorn-pressed-background'` to the two answer tables in `routedViews`. Do not restyle the row here.

The demo run and its query parameters are review fixtures. Real runs use the same routed components and repository interfaces.
