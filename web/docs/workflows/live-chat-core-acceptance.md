# Live Chat Core acceptance follow-up

Hosted QA of merged PR #94 confirmed real Auth0/Core history, new conversation creation and a completed response. An early Stop then remained unconfirmed, and a later saved-state read still reported activity. That read also exposed ordinary `report` markers as literal text. No successful cancellation was claimed for that run.

The adapter now follows the pinned SDK's pending-cancellation contract: repeat cancellation/status checks within a bounded interval, require inactive saved execution, and retain the pending Stop until the backend acknowledgement completes. A terminal stream event cannot independently certify cancellation. A saved active conversation can cancel its verified run after the original stream is gone. Confirmed saved activity remains distinct from an ambiguous local submission; read-only viewing can leave without cancelling another response.

Live artifact markers now project into native cards, with escaped and fenced examples preserved. Opening checks server-confirmed conversation membership before loading content. Reports use the native ReportWorkflow; other types use the read-only GenericArtifactReader and their supplied definition. SplitLayout and Panel own the responsive panes, scrolling and Close. The existing specialized Skills/Artifacts draft authoring flow and Open artifact draft card remain unchanged. Source private reasoning stays excluded.

No SDK/package/lockfile, model, provider, grant, key or infrastructure change is included.

Local verification: 827 runtime/unit tests passed (0 failed/cancelled/skipped), build and ESLint/Stylelint passed. The combined 24-case Chat/replay/Skills/Artifacts browser suite passed, then all nine final general Chat cases plus a fresh review capture passed. These use the real installed SDK/native UI with synthetic external HTTP/Auth0 boundaries. Two new cancellation contract cases failed on the deployed implementation and passed after the fix. Real Core acceptance of this follow-up remains separate.

CI at `3a72ff9` passed runtime and seven browser shards; shard 1 passed 288 cases and timed out in its first Agent Configuration test waiting for the initial list link. The same initial wait failed on one targeted retry, which was cancelled after its live log confirmed the repeated failure. The case passed three local repeats and two fresh-cache runs. A fresh-cache trace showed the lazy authenticated workspace compiling after the token callback. The synthetic Vite server now warms that import graph before the first scene; the measured callback-to-list wait fell from about 1.3 seconds to 0.44 seconds locally. Assertions, timeouts, production code and dependencies are unchanged by this CI correction. New exact-source CI is required.

## UI review

Configured trace `trc_b14731de3d344368acbec624fa0f1544`, screen `/chat/conversations`. Acorn rules revision `ff618469-b0f4-4b68-8aa5-70f8a3c27aba`; standalone revision `a63e875e-f2c6-411d-a2f4-6895af7455c4`. Project detection was used without a fallback warning or lint upgrade.

All four canonical probes passed: artifact Close returns focus, 360px workspace overflow, failed artifact read shows recovery rather than empty content, and guarded leave preserves the target until confirmation. Short-host action reachability, native focus rings, pending duplicate prevention and dismissal/draft retention were independently exercised. Unsupported probes and low-confidence copy judgments remain tool-Unverified.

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
| `information-clarity/page-description-only-when-essential` | judge | acorn-ui | not_applicable | Dismissed by the agent: The diff adds a panel title and supplied report content; it adds no page description beneath the workspace heading. |
| `workflows/secondary-failure-keeps-authoritative-success` | agent | acorn-ui | not_applicable | Dismissed by the agent: The new send path has no toast or notification step; it resolves only after authoritative saved history is read. |
| `composition/dismissal-returns-focus-to-opener` | probe | acorn-ui | pass | Canonical stamped observation or captured visible text. |
| `layout/no-workspace-horizontal-overflow` | probe | acorn-ui | pass | Canonical stamped observation or captured visible text. |
| `layout/surface-actions-reachable-in-short-hosts` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe actions-reachable-short-host. |
| `visual-design/keyboard-focus-is-visible` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe focus-indicator-visible. |
| `visual-design/unavailable-action-cannot-activate` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe pending-action-blocks-repeat. |
| `workflows/close-and-escape-share-dismissal-policy` | probe | acorn-ui | unverified | Bugspray ships no canonical helper for probe dismissal-guards-draft. |
| `workflows/failed-load-is-not-shown-as-empty` | probe | acorn-ui | pass | Canonical stamped observation or captured visible text. |
| `workflows/irreversible-action-requires-confirmation` | probe | acorn-ui | pass | Canonical stamped observation or captured visible text. |
| `information-clarity/destructive-action-names-target-and-consequence` | judge | acorn-ui | unverified | Clef confidence 0.06 is below the 0.70 threshold, so this is not a pass or a change request. Its fail probability was 0.50. |
| `information-clarity/action-label-names-object-and-outcome` | judge | acorn-ui | unverified | Clef confidence 0.09 is below the 0.70 threshold, so this is not a pass or a change request. Its fail probability was 0.53. |
| `information-clarity/error-names-failure-and-recovery` | judge | acorn-ui | pass | Canonical stamped observation or captured visible text. |
| `information-clarity/no-redundant-navigation-title` | judge | acorn-ui | unverified | Clef confidence 0.05 is below the 0.70 threshold, so this is not a pass or a change request. Its fail probability was 0.47. |
| `information-clarity/no-repeated-meaning` | judge | acorn-ui | unverified | Clef confidence 0.47 is below the 0.70 threshold, so this is not a pass or a change request. Its pass probability was 0.79. |
| `composition/one-owner-per-responsibility` | agent | acorn-ui | Agent observation | Agent pass: SplitLayout owns panes; Panel owns title/Close/body scroll; ReportWorkflow/GenericArtifactReader own content; app owns selection, scoped reads and focus return. |
| `composition/use-available-primitive` | agent | acorn-ui | Agent observation | Agent pass: native ArtifactResultItem, SplitLayout, Panel, ReportWorkflow and GenericArtifactReader; no app component CSS. |
| `information-clarity/essentials-stay-outside-disclosure` | agent | acorn-ui | Agent observation | Agent pass: Stop, artifact opening, loading/retry and leave consequences remain visible. |
| `workflows/commit-has-one-named-scope` | agent | acorn-ui | Agent observation | Agent pass: Stop targets the current verified run; artifact opening performs scoped reads only. Viewer fields and exports cannot mutate content. |
| `workflows/inventory-required-behaviors-first` | agent | acorn-ui | Agent observation | Local pass: pending/late cancellation, saved-run Stop, visible cards, scoped read-only body, close focus, uncertain-send safety and authoring regressions. Hosted confirmation remains required. |
| `workflows/preserve-context-on-return` | agent | acorn-ui | Agent observation | Agent pass: Close returns to the retained opener or heading. Selection is per conversation; stale reads cannot reopen a closed panel. Native Composer draft remains retained. |
| `information-clarity/default-exposure-is-earned` | agent | acorn-ui | Agent observation | Agent pass: report content is on demand; loading/recovery appears only in its state. Code examples retain their literal markers. |

## Source review

Reviewed against actual merged main `78a63a40a4292e2ef7e3a613c0bed80a3a7bd819`. No tracker issue was supplied. Checked positive cancellation authority, verified run/conversation identity, captured actor/tenant/session fences, bounded pending checks, acknowledgement ordering, artifact membership, readonly rendering, stale selection fencing and existing authoring dispatch. No outstanding source finding. The material remaining validation is exact-source CI and a new hosted Stop/report/reload test.
