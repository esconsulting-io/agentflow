# Agent Lab Evaluations execution record

[Execution plan and pinned source trace](evaluations-execution-plan.md)

## Test-first record

The first five browser workflows ran against standalone base `72e00daa44a814eea4d0e6f4eb568330482d4cbd` on port 5814. All five failed at the missing route. The Runs and Results headings were absent and the Question sets, launch and cancel controls could not be reached. The transfer extension was checked separately before implementation. Its browser test reached the editor in preview and timed out on the absent Paste or import action.

The evaluation browser specs cover navigation, search and pagination, member/admin/creator permissions, direct links, delayed reads, CRUD read-back, transfer and tool behavior, draft interruption and recovery, preflight-gated setup, cancel/rerun, comparison, filters, and answer, conversation and artifact review. Existing Agent Lab and standalone tenant-switching specs supply the adjacent regression coverage. The unit tests exercise the authenticated adapter and application-owned validation, including a transport that tries to complete after retirement, source-input idempotency, and export round-trip.

## Local checks

- Chromium on port 5814, with two workers, passed 52 tests across the two Evaluations specs, Agent Lab, and standalone tenant switching.
- `pnpm test` passed 1,023 unit tests.
- `pnpm run lint` passed ESLint and Stylelint. `pnpm run build` passed Vue type checking and both Vite builds. Vite reported JavaScript chunks above its size advisory.
- `git diff --cached --check` passed.

## Scope and integration decisions

- Runs and question sets read across the authenticated tenant. Product and nested hierarchy selections provide shell context. The adapter strips hierarchy headers and matches server tenant and principal before dispatch. Member directory selections outside the current token's tenant are explicitly unavailable. Live shell and repository retirement fence old reads. Preview data lives only in preview mode.
- Question-set creation is a user operation. User sets permit creator or verified tenant-admin edits and deletion. A fresh record read precedes mutation and follows a save. Built-in sets remain readable. Tenant-wide run lifecycle operations follow the observed server access rules. Improvement and direct adoption are additionally permission-gated.
- Evaluations uses the installed SDK for authenticated transport, agent candidates, models, recorded conversation timelines and artifacts. The evaluation adapter uses the pinned public routes. If a deployment refuses an operation, the UI offers contextual retry or displays an unavailable state. Launch and retry keep the exact request key through uncertain dispatch in the open form.
- Experiments should link to `/lab/evals?run=<evaluation-run-id>` and may append `&answer=<candidate-attempt-id>`. The answer must belong to that persisted run. The inverse link uses the saved `source_evaluation.session_id`. Configuration review adds saved `evaluation_run_id` and `candidate_position`. Original-result links use saved run and attempt IDs.
- Question transfer supports one-turn CSV/TSV and structured JSON. This implementation rejects an import with conflicting IDs or incomplete fields before modifying the draft, and only offers CSV export when it can preserve the data. Mock responses are edited as JSON using the saved template and contract hash. Artifact review presents saved content in a read-only preview. Improving an answer opens the saved Experiment. Recommendation generation belongs to Experiments.
- The package reference has additional chart variants, artifact rendering and judge trace formatting. Standalone uses a native quality chart, a complete comparison table, and read-only timeline, judge history and saved artifact payloads. Direct validation and adoption use the source-owned routes when present. The older Core candidate branch rejects frozen-repeat inputs at preflight. The same exact frozen setup must pass preflight before the app can launch it.

## UI review

The repository review skill loaded the project's current Bugspray change-detection and rule definitions without modifying hosted state. The local review exercised noninteractive row cells and the keyboard path, native cancel confirmation and Escape focus return, keyboard disclosure behavior, and 390px review and form layouts. Screenshots and native probe captures use synthetic data. The row probe classifies the focusable row ancestor as interactive. A separate browser assertion clicks the status cell itself and verifies the selected run. The keyboard probe reached the actual row through Tab and opened it.

- [Runs desktop](../evidence/evaluations/runs-desktop.png)
- [Results desktop](../evidence/evaluations/results-desktop.png)
- [Answer review at 390px](../evidence/evaluations/review-phone.png)
- [Question editor at 390px](../evidence/evaluations/question-editor-phone.png)
- [Local Bugspray probe observations](../evidence/evaluations/local-ui-probes.json)

The read-only rule review used `acorn-ui` revisions `1b5f102a-9271-4107-8f8f-9e0676543e26` for row activation, `3f50e715-5eee-49e5-8c4e-db732dbb34c4` for destructive confirmation, `32143627-e392-41bd-8fbb-abb02d0a3185` for focus restoration, `3dab79dc-a37c-45ee-8162-3fdcb76f21ff` for disclosure and `7de4c68e-4c9d-4f28-8849-847f50a1efd1` for workspace overflow. The local lint steps apply the project's Acorn and standalone rules. Hosted rule selection and judgment would persist a trace, so they were outside the local-only authorization. Local observations remain unscored by Bugspray.

## Connected verification

All local tests used explicit preview data or synthetic Auth0 and Core HTTP boundaries. The ordinary Core snapshot has no public evaluation routes. Connected acceptance requires an approved deployment with the source evaluation routes, usable authenticated member and admin identities, a budget-enabled test tenant, a runnable candidate and judge, and permission to execute test runs. Verify real worker progression, ledger and scoring results, accepted authentication and role responses, tenant switching, frozen repeat, bulk operations, mock templates and Experiment handoffs there. Those checks remain `unverified` in the canonical registry.
