# Live Chat streaming comparison

Chat uses the actual Acorn ChatWorkflow, Composer, MainAgentTurn, ToolCallReader, AgentCall and ReportWorkflow. This follow-up corrects core streaming behavior using the read-only SNC-SPA reference `66a630e7cb610f07703fcff569897c480fe40c71`: `useChatApiAndStream.ts`, `useUnifiedStream.ts`, `timelineProcessor.ts`, `store/modules/artifacts.ts` and `__fixtures__/liveStreamContract.json`. No package or SDK version changes are included.

## Corrected behavior

- Root agent-start events update Main. Called-agent identity, input and accumulated text survive later events.
- Tool progress/result deltas replace the latest supplied value per call through native progress/partial readers, without polluting assistant prose. Manual disclosures persist.
- Rapid deltas coalesce for 32ms and flush before lifecycle changes, Stop and recovery cutover.
- Structured artifact updates retain precedence over an earlier text marker, preserving the live title and body. The SDK regression failed before this correction; the browser case now includes that earlier marker.
- Same-conversation artifact deltas update an already authorized open reader. Foreign identities and stale sequence numbers are ignored. A final membership-scoped read refreshes the retained reader without losing body or focus.
- Detached streams follow the SDK recovery API once. Canonical snapshots replace provisional entries without replaying the prompt. Recovered artifact partials update the selected reader.
- Explicitly hidden invocations and descendants, phase events and private reasoning stay out of the transcript. Hidden root bookkeeping does not hide a later public root answer.
- Early Stop waits for a durable run matching the captured conversation and caller-owned message ID, then cancels that run. It does not depend on a first text frame or guess a root handle. Only Core's specific cancellation-handle-not-ready conflict remains pending; unrelated active conflicts surface. Terminal completion races reconcile saved state without claiming cancellation.

## Previous dev evidence and remaining acceptance

PR95 merged as `6d1271c2dc115eef9086d61d58d4533342527fa1` and deployed as Worker `07621cd6-37ed-43bc-bce0-86c39a43cd68`. That merge includes PR99's Skills catalog changes and differs from the PR95 candidate. This branch incorporates main `7749d4ca3f8602b79436478f11ca86cdd7a992f9`, including PR99 and PR98's passive-heading focus patch. Exact frozen dependencies were reinstalled with elements patch hash `d544a13d3a9d1e8dbbff8a6e75f1a22605b61c9b7544708fedf70b3fae68f9d3`.

On that deployed revision, real Main replies, history after reload, native report cards/full report reader, and a fresh Artifacts Open artifact draft preview worked. No global artifact type was registered. Immediate early Stop still returned an unconfirmed outcome, motivating this branch's durable-run fix. The exact first hosted cancellation HTTP status was unavailable; the source investigation is not an observed network receipt.

This branch still needs exact-source CI, normal merge, automatic dev deployment and real hosted early Stop/reply/reload/report/authoring acceptance. Full questions/approvals, uploads, selectors and all SNC-SPA workflows are outside this scoped streaming comparison. Skills generation depending on held model-policy work remains unverified.

## Verification and source review

All 839 runtime tests pass, with no failures, skips or cancellations. Typecheck/build and ESLint/Stylelint pass. All 27 browser cases pass again after incorporating PR98, covering Chat, replay, Skills/Artifacts authoring, live progress/results and report updates, paused reading, separate drafts, focus and Stop. External HTTP/Auth0 boundaries are synthetic; the SDK and native UI are real. Focused startup, recovery, artifact-body and visibility regressions failed before their corrections.

Separate inline review passes covered the Chat diff and integration onto `7749d4c`: actor/tenant fences, exact run/message identity, bounded cancellation, terminal races, recovery replacement, artifact membership/stale reads and native contracts. No unresolved blocking finding remains. This was self-review, not independent review; no issue brief or repository risk taxonomy applies. Material risks are startup timing, recovery replacement and late artifact reads. CI requires runtime tests, scene coverage, eight browser shards, build and design lint.

## UI review before push

Screen `/chat/conversations`, project `agentflow-standalone`, trace `trc_563e97ed12bc49148c25e1894552f75c` in Bugspray Design rules → Rule traces. Database configuration; no fallback or package upgrade.

The helper descriptor was passed unchanged. Its changed-line detector omitted factory-mounted Chat components because the diff changes their value projection rather than tags/imports. This limits component-specific selection; native ownership was checked manually. Rules were not modified.

| Tier | Rule | Rule set / revision | Result and evidence |
| --- | --- | --- | --- |
| Lint | `composition/native-controls-use-acorn-enhancers` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `composition/native-link-and-button-semantics` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/app-css-geometry-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/approved-palette-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/no-app-interaction-states` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/no-control-restyling` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `composition/supplied-text-uses-acorn-typography` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/no-inline-presentation-style` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/icons-through-appicon` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Lint | `standalone/spacing-scale-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | Pass; complete ESLint/Stylelint run reported no failing rules. |
| Probe | `visual-design/keyboard-focus-is-visible` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Bugspray unverified: no canonical helper. Manual Tab/Shift+Tab/Enter passed for tool/progress summaries, Open artifact, Close artifact and Stop; inspected screenshots show native focus outlines. |
| Agent | `composition/use-available-primitive` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Manual pass: native ToolCallReader progress/delta APIs, AgentCall activity/blocks, retained ReportWorkflow; no custom control styling. |
| Agent | `workflows/inventory-required-behaviors-first` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Manual local pass for the inventory above; hosted acceptance pending. Browser cases verify disclosures, final replacement, focus, drafts, reading point, Stop and authoring. |
| Agent | `workflows/secondary-failure-keeps-authoritative-success` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Dismissed: this diff adds stream projection, saved-state reconciliation and native reader updates; no toast, notification or secondary delivery callback. |

Bugspray recorded ten passes, one not applicable, one unverified probe and two delegated manual checks, with no recommended changes. Evidence: `/tmp/live-chat-parity-ui-evidence.json`, five `/tmp/live-chat-parity-focus-*.png` captures, desktop/narrow partial-result captures. After incorporating PR98, the throwaway review capture again passed live report replacement and keyboard Stop, and PR98's wide/narrow passive-title/action-focus regression passed separately. All five updated focus captures were inspected.
