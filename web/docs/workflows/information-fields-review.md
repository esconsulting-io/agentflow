# Always-editable information fields: merge review

Screen: `/configuration/agents/:agentId/config`; secondary surface: MCP server settings. Review used real installed app/SDK with synthetic identity/API fixtures. This is local verification, not connected-service acceptance.

Bugspray trace: `trc_1fe66cdd72c143cc80bd5dd72167455f`. Completed checks recommended no changes. ESLint and Stylelint reported no failures. Canonical probes passed for 360px overflow, model-load failure versus empty state, and returning MCP focus after Escape. The MCP Close control was also exercised. The six unavailable probe helpers and three low-confidence copy judgments below remain open as automated checks; they are not counted as passes.

Revalidated after merging standalone main `6b99038e4b69389079302d6ef04c83de0a970410` and reproducing the final Acorn candidate `dfd9ffe1481c073bb74af6b28f214b63b989ba92`. The candidate retains the full Chat workspace required by main alongside the field changes and preserves ordinary ResourceReference hover-token customization; the app keeps main's table result-sizing patch. Build, lint, all 924 unit/runtime tests and 30 browser cases covering fields, scoped clear/save, Chat, streaming and the skills table passed against the final archives. The agent-tier judgments below were checked against the merged source, refreshed wide/narrow renders and these behavior checks; their ownership and scope conclusions remain unchanged.

Rules came from `acorn-ui` revision `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` and `agentflow-standalone-app` revision `a63e875e-f2c6-411d-a2f4-6895af7455c4`.

| Tier | Rule | Rule set / revision | Result and evidence |
| --- | --- | --- | --- |
| lint | `composition/icon-only-control-has-accessible-name` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/icon-button-has-name. |
| lint | `composition/native-controls-use-acorn-enhancers` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/no-raw-controls. |
| lint | `composition/native-link-and-button-semantics` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/no-click-only-element. |
| lint | `standalone/app-css-geometry-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's stylelint run reported none of property-disallowed-list, declaration-property-value-allowed-list. |
| lint | `standalone/approved-palette-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's stylelint run reported none of color-no-hex, color-named, function-disallowed-list. |
| lint | `standalone/no-app-interaction-states` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's stylelint run reported none of selector-pseudo-class-disallowed-list. |
| lint | `standalone/no-control-restyling` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's stylelint run reported none of selector-disallowed-list. |
| lint | `visual-design/approved-palette-only` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's stylelint run reported none of acorn/no-raw-color. |
| lint | `visual-design/no-component-internal-overrides` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's stylelint run reported none of acorn/no-component-internal-selectors. |
| lint | `composition/action-footer-contains-only-buttons` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/footer-buttons-only. |
| lint | `composition/button-icons-use-icon-marker` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/button-icon-marker. |
| lint | `composition/supplied-text-uses-acorn-typography` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/use-acorn-typography. |
| lint | `standalone/no-inline-presentation-style` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's eslint run reported none of vue/no-restricted-static-attribute. |
| lint | `visual-design/destructive-variant-means-destructive` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/destructive-variant-matches-action. |
| lint | `visual-design/one-primary-action-per-group` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/single-primary-action. |
| lint | `visual-design/only-published-acorn-tokens` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's stylelint run reported none of acorn/known-tokens. |
| lint | `visual-design/spacing-uses-named-scale` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's stylelint run reported none of acorn/spacing-named-scale. |
| lint | `composition/switch-label-names-the-setting` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: The agent's eslint run reported none of acorn/no-switch-state-text. |
| lint | `standalone/icons-through-appicon` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's eslint run reported none of vue/no-restricted-html-elements, no-restricted-imports. |
| lint | `standalone/spacing-scale-only` | agentflow-standalone-app / `a63e875e-f2c6-411d-a2f4-6895af7455c4` | pass: The agent's stylelint run reported none of declaration-property-value-allowed-list. |
| probe | `workflows/irreversible-action-requires-confirmation` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | not_applicable: Dismissed by the agent: The diff adds Clear for unsaved Config drafts; it does not change P17 deletion, permanent operations or their confirmation. |
| judge | `information-clarity/destructive-action-names-target-and-consequence` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | not_applicable: Dismissed by the agent: No permanent deletion action or confirmation copy changes; Clear discards only unsaved Config values. |
| judge | `information-clarity/no-redundant-navigation-title` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | not_applicable: Dismissed by the agent: No visible navigation heading is added or changed; existing Agent sections remains an accessible landmark name. |
| judge | `information-clarity/page-description-only-when-essential` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | not_applicable: Dismissed by the agent: The diff adds no page description; the existing Config heading and section descriptions remain unchanged. |
| agent | `workflows/secondary-failure-keeps-authoritative-success` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | not_applicable: Dismissed by the agent: The diff adds no toast, notification or secondary delivery; authoritative save/session outcomes remain in the existing save owner. |
| probe | `composition/dismissal-returns-focus-to-opener` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: Canonical helper observations matched the rule. |
| probe | `information-clarity/reveal-invalid-field-before-focus` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe invalid-field-revealed. |
| probe | `layout/no-workspace-horizontal-overflow` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: Canonical helper observations matched the rule. |
| probe | `layout/surface-actions-reachable-in-short-hosts` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe actions-reachable-short-host. |
| probe | `visual-design/keyboard-focus-is-visible` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe focus-indicator-visible. |
| probe | `visual-design/unavailable-action-cannot-activate` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe pending-action-blocks-repeat. |
| probe | `workflows/close-and-escape-share-dismissal-policy` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe dismissal-guards-draft. |
| probe | `workflows/failed-load-is-not-shown-as-empty` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: Canonical helper observations matched the rule. |
| probe | `information-clarity/disclosure-keyboard-and-focus` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Bugspray ships no canonical helper for probe disclosure-keyboard-focus. |
| judge | `information-clarity/action-label-names-object-and-outcome` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Clef confidence 0.66 is below the 0.70 threshold, so this is not a pass or a change request. Its pass probability was 0.87. |
| judge | `information-clarity/error-names-failure-and-recovery` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | pass: Canonical helper observations matched the rule. |
| judge | `information-clarity/helper-text-adds-information` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Clef confidence 0.09 is below the 0.70 threshold, so this is not a pass or a change request. Its pass probability was 0.52. |
| judge | `information-clarity/no-repeated-meaning` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | unverified: Clef confidence 0.03 is below the 0.70 threshold, so this is not a pass or a change request. Its pass probability was 0.45. |
| agent | `composition/one-owner-per-responsibility` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: MainWorkArea owns page scrolling and inset; SettingsSection owns section layout; Acorn FormField/ConfigurationForm own controls and spacing. Workspace/scene edit session owns drafts; Config owns its Name focus target. MCP Panel retains dismissal ownership. |
| agent | `composition/use-available-primitive` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: uses Acorn Form, ConfigurationForm, FormField, Combobox, Select and Button. Only added app CSS aligns the fact label/icon with an existing spacing token. |
| agent | `information-clarity/essentials-stay-outside-disclosure` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: identity, model, required fields and save/reset remain directly visible; advanced sampling stays in the existing disclosure and existing error reveal behavior is retained. |
| agent | `workflows/commit-has-one-named-scope` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: Save config and Clear/ Clear config target Config; Save instructions targets Instructions; Save changes retains the explicit aggregate scope. Reset never issues a delete or save request. |
| agent | `workflows/inventory-required-behaviors-first` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: inventory includes implicit Config interaction, explicit Instructions editing, scoped/aggregate save, partial success, permissions, navigation guards, reset, focus, dropdown geometry and textarea overflow. Existing scene owners and behavior statuses are preserved. |
| agent | `workflows/preserve-context-on-return` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass in reviewed flows: existing selected-agent, query/history and draft owners remain; P08 return and agent-switch regressions are retained. Separate Instructions and Config drafts use the existing section domains. |
| agent | `information-clarity/default-exposure-is-earned` | acorn-ui / `ff618469-b0f4-4b68-8aa5-70f8a3c27aba` | Pass: quiet fields expose editable values immediately. Save/Clear and Unsaved changes appear when relevant; the explicit whole-agent workflow stays available from Instructions. Existing advanced groups remain deferred. |

Manual evidence and limits:

- At 360px the Config values, labels and actions fit without horizontal scrolling. Wide and narrow rendered screenshots were inspected.
- At a 192px viewport height the Name field and Save config were brought into view by focus. Full keyboard traversal of every control at that height remains unverified.
- Required Name validation stays beside the field. The existing sampling/field reveal regressions cover disclosure errors; the server has no canonical helper for this check.
- Busy-save duplicate activation and page focus recovery are covered by the P15 busy regression. Native Acorn focus styling was inspected on the Name field; an exhaustive focus-ring audit remains unverified.
- MCP Close and Escape were exercised on a clean panel. Dirty dismissal remains covered by existing MCP/agent guard tests; no new dismissal implementation was introduced.
- Disclosure keyboard opening and value retention use existing Acorn behavior. A new canonical collapse-while-focused probe is unavailable; this remains open.
- The bundled capture helper supports readText but not the newer readCopy API. Captured single examples only were judged; no exhaustive copy-review claim is made.

Reconciliation fixes found in review: retained save/cancel notices, kept inline Config and explicit whole-agent sessions distinct, restored focus after save actions, and suppressed an incorrect Read only badge on editable clean Config. Programmatic focus no longer starts a fresh edit session or clears relationship feedback. P08 owns save-action recovery through Config's registered Name target; deletion keeps its own recovery focus. Targeted save, relationship, deletion and scene regressions verified these boundaries.

The final shared ConfigurationForm correction clears hidden On/Off display text while editing so native switch labels remain exact. All 20 tool-settings and information-field browser checks passed against the reproduced candidate, including native label lookup, keyboard focus, partial-save retry and MCP settings. The browser evidence was recaptured and reviewed on the same trace after adoption; no confirmed failures were reported.

