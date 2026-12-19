# General live Chat integration

General Chat at `/chat/conversations` now uses the selected workspace's scoped SDK repository. The tools authoring `/chat` route remains separate. Skills-first then Artifacts authoring dispatch, keyed intents, launch/return and dirty guards are retained from merged PRs #91 and #92.

Transport captures authenticated identity and selected tenant per operation, lists visible `user_chat` conversations, requires verified send authority, and keeps private reasoning out of the transcript. New conversations adopt the Core ID while retaining their mounted Composer. Stop waits for accepted execution, backend cancellation and an independent saved-state read. Ambiguous sends remain blocked until matching run evidence is available; a lost create acknowledgement reconciles by the caller-owned origin ID.

Acorn remains the exact frozen 0.86.2 archive set at `63df19cca5c39657cddd0d2b42b24225785e27b3`, with SDK `2.2.41-alpha.43356182732.1`. Every existing compatibility hunk is retained. The Elements patch adds only the source-built Select retirement fix from [Acorn PR #490](https://github.com/esconsulting-io/agentflow-ui-neutral/pull/490), source `2f6813da3d6c5e1d3e48007f60eb3c4486ce05b3`. Package archives and versions are unchanged. No model, provider, grant or infrastructure changes are part of this delivery.

Local validation: full runtime/unit suite 820 passed; focused Chat suite 18 passed, including natural completion while backend Stop remains pending. Build and ESLint/Stylelint passed. Native browser checks: 6 live Chat + 4 replay + 8 Artifacts authoring + 4 Skills authoring passed. The live Chat fixture uses the installed SDK and a loopback SSE server, with only external Auth0/Core boundaries synthetic. These are not live Core acceptance results.

## UI review

`review-ui-before-push`, screen `/chat/conversations`, trace `trc_5166c8a1e45e4c409eaff916c8a237e1`. Detection came from the configured project; no fallback warning or lint upgrade. Rule sets: Acorn `ff618469-b0f4-4b68-8aa5-70f8a3c27aba`; standalone `a63e875e-f2c6-411d-a2f4-6895af7455c4`.

Canonical overflow and guarded high-impact leave probes passed. Escape returned focus to its launcher, but that probe reports Unverified because the semantic role locator is absent while the dialog makes its background inert. Manual checks independently verified Escape/Keep retain the draft, New conversation focuses Composer, actions and Composer remain reachable at a 192px viewport height, and native focus rings are visible. Backend early Stop and uncertain-send duplicate prevention have separate executable browser tests. Checks without canonical helpers and low-confidence Clef results remain Unverified, not tool passes.

| Rule | Tier | Rule set | Result | Evidence / reason |
| --- | --- | --- | --- | --- |
| `composition/icon-only-control-has-accessible-name` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/icon-button-has-name. |
| `composition/native-controls-use-acorn-enhancers` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/no-raw-controls. |
| `composition/native-link-and-button-semantics` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/no-click-only-element. |
| `standalone/app-css-geometry-only` | lint | agentflow-standalone-app | pass | The agent's stylelint run reported none of property-disallowed-list, declaration-property-value-allowed-list. |
| `standalone/approved-palette-only` | lint | agentflow-standalone-app | pass | The agent's stylelint run reported none of color-no-hex, color-named, function-disallowed-list. |
| `standalone/no-app-interaction-states` | lint | agentflow-standalone-app | pass | The agent's stylelint run reported none of selector-pseudo-class-disallowed-list. |
| `standalone/no-control-restyling` | lint | agentflow-standalone-app | pass | The agent's stylelint run reported none of selector-disallowed-list. |
| `composition/action-footer-contains-only-buttons` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/footer-buttons-only. |
| `composition/button-icons-use-icon-marker` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/button-icon-marker. |
| `composition/supplied-text-uses-acorn-typography` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/use-acorn-typography. |
| `standalone/no-inline-presentation-style` | lint | agentflow-standalone-app | pass | The agent's eslint run reported none of vue/no-restricted-static-attribute. |
| `visual-design/destructive-variant-means-destructive` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/destructive-variant-matches-action. |
| `visual-design/one-primary-action-per-group` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/single-primary-action. |
| `composition/switch-label-names-the-setting` | lint | acorn-ui | pass | The agent's eslint run reported none of acorn/no-switch-state-text. |
| `standalone/icons-through-appicon` | lint | agentflow-standalone-app | pass | The agent's eslint run reported none of vue/no-restricted-html-elements, no-restricted-imports. |
| `standalone/spacing-scale-only` | lint | agentflow-standalone-app | pass | The agent's stylelint run reported none of declaration-property-value-allowed-list. |
| `information-clarity/reveal-invalid-field-before-focus` | probe | acorn-ui | not_applicable | Dismissed by the agent: The new Chat view has no editable field inside a collapsible region; the sole FormField labels the native conversation picker. |
| `information-clarity/disclosure-keyboard-and-focus` | probe | acorn-ui | not_applicable | Dismissed by the agent: The new general Chat composition adds no disclosure; ordinary native tool/agent readers retain their shared library behavior. |
| `information-clarity/helper-text-adds-information` | judge | acorn-ui | not_applicable | Dismissed by the agent: The new conversation picker has a label and no helper or description text. |
| `information-clarity/no-standard-keyboard-tips` | judge | acorn-ui | not_applicable | Dismissed by the agent: The changed Chat view contains no persistent keyboard instruction text. |
| `workflows/secondary-failure-keeps-authoritative-success` | agent | acorn-ui | not_applicable | Dismissed by the agent: The new send path has no toast or notification step; it resolves only after authoritative saved history is read. |
| `composition/dismissal-returns-focus-to-opener` | probe | acorn-ui | unverified | See trace; canonical baseline could not be measured. |
| `layout/no-workspace-horizontal-overflow` | probe | acorn-ui | pass | Captured canonical observation / visible text. |
| `layout/surface-actions-reachable-in-short-hosts` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe actions-reachable-short-host. |
| `visual-design/keyboard-focus-is-visible` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe focus-indicator-visible. |
| `visual-design/unavailable-action-cannot-activate` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe pending-action-blocks-repeat. |
| `workflows/close-and-escape-share-dismissal-policy` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe dismissal-guards-draft. |
| `workflows/irreversible-action-requires-confirmation` | probe | acorn-ui | pass | Captured canonical observation / visible text. |
| `information-clarity/destructive-action-names-target-and-consequence` | judge | acorn-ui | unverified | Clef confidence 0.06 is below the 0.7 threshold. |
| `information-clarity/action-label-names-object-and-outcome` | judge | acorn-ui | unverified | Clef confidence 0.09 is below the 0.7 threshold. |
| `information-clarity/error-names-failure-and-recovery` | judge | acorn-ui | pass | Captured canonical observation / visible text. |
| `information-clarity/no-redundant-navigation-title` | judge | acorn-ui | unverified | Clef confidence 0.05 is below the 0.7 threshold. |
| `information-clarity/no-repeated-meaning` | judge | acorn-ui | unverified | Clef confidence 0.22 is below the 0.7 threshold. |
| `composition/one-owner-per-responsibility` | agent | acorn-ui | Agent observation | Pass (agent): shell and navigation belong to AppLayout/MainWorkArea; workflow owns Composer/transcript/scroll; native ConfirmationDialog owns dismissal; controller owns per-conversation state. |
| `composition/use-available-primitive` | agent | acorn-ui | Agent observation | Pass (agent): native ChatWorkflow, Composer, MessageScroller, timeline items, ConversationList, Select, Button and ConfirmationDialog used; no new component CSS. |
| `information-clarity/essentials-stay-outside-disclosure` | agent | acorn-ui | Agent observation | Pass (agent): send, stop, recovery and leave consequences stay visible. |
| `workflows/commit-has-one-named-scope` | agent | acorn-ui | Agent observation | Pass (agent): Send targets one current conversation; Stop targets its execution; Stop and leave waits for backend cancellation and discards only local drafts. |
| `workflows/inventory-required-behaviors-first` | agent | acorn-ui | Agent observation | Local pass; hosted acceptance pending: list/history/new/send/stream/stop/recovery/reload and retained Skills/Artifacts authoring covered at the SDK HTTP boundary. Real Auth0/Core is a separate gate. |
| `information-clarity/default-exposure-is-earned` | agent | acorn-ui | Agent observation | Pass (agent): conversation selection, transcript and compose remain primary; Stop and recovery appear only when relevant. |

## Source review

Reviewed against merged main `670b888e4e2d3863960af9f20a0a7f7b3d7077fc`. No tracker issue was provided; the direct user request defines the integration scope. Reviewed tenant/actor fences, positive write authority, creation acknowledgement loss, run receipt recovery, actual cancellation, disposal fencing and retained authoring dispatch. No outstanding source finding. Material risk is real Core transport/stream behavior; normal protected CI and hosted signed-in QA remain required before completion.
