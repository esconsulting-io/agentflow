# Experiment response actions and evaluation validation

[Follow-up plan and pinned source references](admin-experiments-response-plan.md). This change follows Experiments commit `d2879e368986103a3dc0707587888eb178088010` on `andy-codex/admin-surfaces-experiments-20261120`. Verification used the app, installed SDK, and Acorn controls with synthetic Auth0 and Core responses on port 5812.

| Behavior | What the local checks verified |
| --- | --- |
| `LAB-07` · `lab.feedback.set`, `lab.feedback.clear` | Set, change, reload and clear persisted feedback on the assistant part tied to the selected saved request. The clear sends explicit null. An interrupted response reconciles through the authoritative timeline with a single PATCH. Viewer and historical sessions suppress response writes. |
| `LAB-08` · `lab.trace.open`, `lab.trace.inspect-step` | Open the waterfall from a saved response and inspect operation, timing, input and output. The same conversation serves two turns in the fixture. Its other turn stays outside the waterfall and debug projection. A debug permission refusal keeps the ordinary trace readable. Read-only sessions can view the ordinary trace. |
| `LAB-09` · `lab.agent.promote` | Submit the exact completed turn and slot with a trimmed name and description. Verify the accepted new agent ID under the expected parent in an independent catalog read. Recover from a failed catalog read without sending another create request. The verified promotion signals the Agents shell to refresh its catalog. |
| `lab.experiments.evaluation.open` | Open the source with `/lab/evals?run=<run-id>&answer=<attempt-id>`. A derived validation with only a run ID links by `run`. On the reverse route, `evaluation_run_id` and zero-based `candidate_position` resolve only through the authorized session's ordered saved run references. Unit checks cover unknown run IDs and malformed positions. |
| Evaluation-derived variant workflow | Read the response-shaped session contract, generate and reject a proposal, then generate, approve and validate a saved same-agent variant. Verify the original question and original question-set request shapes, positive cap, loss recovery with the same idempotency key and payload, source and order verification, and the unavailable route state. |

Tenant scope and response provenance are checked at each mutation. When Core's shared settings response contains a null user ID, the repository uses the issuer and human subject of the same frozen bearer Core accepted. Standalone admins use the role returned by the tenant directory. Token-mode workspaces use the existing tenant-admin scope check. Core remains authoritative for the tenant, session and lane grants. Browser cases synthesize the shared-settings response and the admin grant.

## Deployment and owner handoff

- The ordinary Core pin `00aca4de2cd255f48378777df569e7f8c48c6906` lacks the external evaluation router. The compatible contract is mounted by the evaluation-enabled pin `dc3d3d12355bb1b60cba3dcebaf0c82b5523b01f`. It requires enabled budget enforcement, a tenant-admin principal, writable Lab session access, and runnable candidate and judge models. It accepts one or two variants for the original question and one for the original question set. Connected verification must confirm the deployed route and those prerequisites before hosted use.
- SNC-SPA also offers independent validation question sets and adoption by exact evaluated run and candidate position. The evaluation-enabled Core request rejects extra validation fields, and its response promotion selects the latest eligible question-set run for a variant. Exact evaluated-run adoption and independent question-set controls remain gated on a deployed contract exposing those identities.
- The Evaluations and integration worktrees own the destination page and an authorized round trip. Verify the raw `answer` ID on the source attempt, an evaluation status link, and the reverse position in that integrated flow. No real Auth0, model or judge execution was exercised. Connected E2E status and approval remain open.
- The debug view projects authorized call summaries. Raw request snapshots and the separate per-call context usage drill-down are outside this waterfall. If promotion loses its create response before Core supplies a new agent ID, the API provides no uniquely attributable receipt. The mounted repository blocks replay and directs the user to the catalog. This guard is in memory.

## Local verification

The red run failed at the five missing response action and evaluation handoff checkpoints before production changes. All existing Behavior IDs, status objects, and E2E mappings were preserved.

| Check | Result |
| --- | --- |
| `AGENTFLOW_LOCAL_TEST_PORT=5812 pnpm test:browser tests/browser/experiment-response-actions.spec.ts tests/browser/experiments-migration.spec.ts tests/browser/experiments-review.spec.ts tests/browser/agent-lab.spec.ts tests/browser/standalone-access.spec.ts --workers=2` | 62 passed in 41.5 seconds. |
| `pnpm test` | 1,023 passed, 0 failed or skipped. |
| `pnpm lint` | ESLint and Stylelint passed. |
| `pnpm build` | Vue type checks and Worker and client bundles passed. Vite reported its large-chunk advisory. |
| `git diff --check` and registry audit | Clean. All 760 behavior IDs and connected test mappings stayed unique and intact. |
| UI review · `/lab/experiments` | Four canonical observations matched their expected before and after states. Escape closed the trace and returned focus to the trace and promotion launchers. At 320 × 568, the trace, promotion and validation dialogs had no horizontal overflow. The narrow forms kept their actions reachable. The trace and promotion review reported no Acorn or Vue warnings. |

The UI change detector and read-only rule configuration were checked for Bugspray project `agentflow-standalone`. Local results cover `acorn-ui` dismissal focus (revision `32143627-e392-41bd-8fbb-abb02d0a3185`) and no horizontal overflow (revision `7de4c68e-4c9d-4f28-8849-847f50a1efd1`). No rules were dismissed. Screenshots and canonical JSON are in `/tmp/agentflow-experiment-response-review` on the execution host. Hosted rule selection and verification store traces, so hosted verdicts and a trace ID remain open under the local-only authorization. Real-device and screen-reader checks also remain open.
