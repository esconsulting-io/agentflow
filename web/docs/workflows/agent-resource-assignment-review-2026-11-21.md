# Agent resource assignment review

The required table and drawer behavior passes the scoped browser review. Bugspray found no confirmed failures, but its overall result remains incomplete: four probes have no helper, one row probe has an unusable pointer classification, and four copy examples are below the project’s confidence threshold. These remain unverified in Bugspray.

Reviewed screen: `/configuration/agents/:agentId/skills`, using synthetic SDK fixtures in the actual application. Source includes the table/copy change and Acorn lint upgrade, merged with main through `307c5fe`. Rule trace: `trc_d67518e30b154c83a5158ad4b66f2055`, available under Bugspray **Design rules → Rule traces**.

## Behavior and verification

- ResourceAssignment owns the assigned table and native selection drawer. Resource identity, bounded Description and row menu have separate roles. Full descriptions remain searchable and readable in details and the drawer.
- Long names expose the full name through the native Tooltip. Identity inspection and row inspection restore focus to their respective openers.
- The supplied resource order is preserved until a user explicitly sorts, retaining the main parent first. Parent assignment has no unsupported View action and recovers focus to the row menu or the visible recovery action after a refused change.
- The generic autosave description is removed. Existing pending, saved, failed and reconciliation feedback remains tied to the affected operation.
- The table patch is ported onto the current main’s Acorn runtime **0.87.1**. Three-way merging preserves the released Chat background, composer and navigation behavior; only the ResourceAssignment implementation, declarations and native styles differ from main’s existing residual patch.
- The recorded development lint package is the actual **0.87.3** build from Acorn `f5f8b1781a3107b7596e9beba6642ee4dd7f5fbe`, with exact archive integrity. Both placement rules run as errors through the real app configuration. No fallback rules or confidence thresholds were changed.
- Full source ESLint and Stylelint, production build, 1,055 unit tests and three lint consumer tests passed. The 90 upstream lint package tests also passed. Focused parent-order, menu, refusal and keyboard checks passed. Full table, creation, relationships, access, deletion and catalog suites and required hosted checks are recorded on [PR #136](https://github.com/esconsulting-io/agentflow-standalone-app/pull/136).
- Fresh browser capture checks passed for 320px overflow, 728×320 drawer reachability, keyboard focus, aligned row roles, narrow RTL, failed-load recovery, native dismissal and contextual copy.

## Bugspray results

The 13 lint rules and three canonical probes passed. Five rules were dismissed as outside this diff’s reachable behavior, with reasons below. Eight selected rules remain unverified. Agent checks are reported separately.

| Rule | Rule set | Revision | Bugspray result | Evidence or limitation |
| --- | --- | --- | --- | --- |
| composition/native-controls-use-acorn-enhancers | acorn-ui | `2075be83-b04d-42ee-b02c-865a85439ec1` | pass | The agent's eslint run reported none of acorn/no-raw-controls. |
| composition/native-link-and-button-semantics | acorn-ui | `1a1ea395-38c1-4ddf-8161-c86df25901d6` | pass | The agent's eslint run reported none of acorn/no-click-only-element. |
| standalone/app-css-geometry-only | agentflow-standalone-app | `3a5f7fb5-064a-4f2b-bd54-d2ac70279042` | pass | The agent's stylelint run reported none of property-disallowed-list, declaration-property-value-allowed-list. |
| standalone/approved-palette-only | agentflow-standalone-app | `31914dae-2339-4b0d-84cd-00d094bfe98a` | pass | The agent's stylelint run reported none of color-no-hex, color-named, function-disallowed-list. |
| standalone/no-app-interaction-states | agentflow-standalone-app | `a78deba3-b9b9-4c38-8a7d-26474a6ef4ea` | pass | The agent's stylelint run reported none of selector-pseudo-class-disallowed-list. |
| standalone/no-control-restyling | agentflow-standalone-app | `eba866cd-3bd0-40db-ac18-4a73a8717b18` | pass | The agent's stylelint run reported none of selector-disallowed-list. |
| composition/supplied-text-uses-acorn-typography | acorn-ui | `ecb8242e-29b3-4801-8469-019cbe838b09` | pass | The agent's eslint run reported none of acorn/use-acorn-typography. |
| composition/supporting-copy-has-an-anchor | acorn-ui | `3093b815-2295-4703-a556-d1a1dc60c6de` | pass | The agent's eslint run reported none of acorn/supporting-copy-has-an-anchor. |
| information-clarity/metadata-matches-header-scope | acorn-ui | `6799b247-d003-424d-acca-47d88facf62c` | pass | The agent's eslint run reported none of acorn/metadata-matches-header-scope. |
| standalone/no-inline-presentation-style | agentflow-standalone-app | `5b6d979f-94b4-4c38-a044-4a29f7d1e253` | pass | The agent's eslint run reported none of vue/no-restricted-static-attribute. |
| composition/row-action-column-has-no-visible-header | acorn-ui | `fb46e46c-6d38-446b-99d2-49d1bcfe76a1` | pass | The agent's eslint run reported none of acorn/no-actions-column-header. |
| standalone/icons-through-appicon | agentflow-standalone-app | `9ba36f92-362f-4f0c-b205-1f10dc344fdb` | pass | The agent's eslint run reported none of vue/no-restricted-html-elements, no-restricted-imports. |
| standalone/spacing-scale-only | agentflow-standalone-app | `eda9b3e7-7e6d-4691-b5ac-ff9342d117b9` | pass | The agent's stylelint run reported none of declaration-property-value-allowed-list. |
| workflows/irreversible-action-requires-confirmation | acorn-ui | `3f50e715-5eee-49e5-8c4e-db732dbb34c4` | not applicable | Dismissed by the agent: The changed individual action removes agent membership and cannot delete a resource. The existing bulk confirmation is retained and its cancel/no-write behavior is covered by the P12 regression suite. |
| information-clarity/no-redundant-navigation-title | acorn-ui | `f38b5a8c-605c-441b-a563-74596504fd0c` | not applicable | Dismissed by the agent: The Skills surface has no visible heading above its navigation links that repeats the active scope; the diff adds no navigation title. |
| information-clarity/page-description-only-when-essential | acorn-ui | `ccd266c2-8da2-48ac-95d8-8df146694749` | not applicable | Dismissed by the agent: P12 removes the generic autosave description entirely; the rendered Skills page has no page description to judge. |
| workflows/secondary-failure-keeps-authoritative-success | acorn-ui | `49120f5a-10ad-42a7-aa6c-3a414d1ffcfe` | not applicable | Dismissed by the agent: The diff changes the native table and event opener, not the write-outcome or notification delivery path; no secondary notification is introduced. |
| composition/config-pages-use-stacked-fields | acorn-ui | `0d06b607-2ce2-4090-ba44-eedbd7659cbc` | not applicable | Dismissed by the agent: The Skills screen is a membership collection and native selection drawer. P14 changes unsupported inspection and menu focus recovery; its existing configuration fields, labels and stacked layout are unchanged. |
| composition/dismissal-returns-focus-to-opener | acorn-ui | `32143627-e392-41bd-8fbb-abb02d0a3185` | pass | Selected lint or canonical probe completed. |
| layout/no-workspace-horizontal-overflow | acorn-ui | `7de4c68e-4c9d-4f28-8849-847f50a1efd1` | pass | Selected lint or canonical probe completed. |
| layout/surface-actions-reachable-in-short-hosts | acorn-ui | `135daef0-4b28-4407-aedd-c5f8c312a3f3` | unverified | No canonical helper. Independent browser check passed at 728×320: search, last choice and Close remain reachable in the drawer. |
| visual-design/keyboard-focus-is-visible | acorn-ui | `d1e0d3f0-aaab-4308-ac5b-ba49206ad3ad` | unverified | No canonical helper. Real keyboard navigation produced a visible native outline on the identity; focus and tooltip checks passed. |
| workflows/actionable-row-opens-record | acorn-ui | `1b5f102a-9271-4107-8f8f-9e0676543e26` | unverified | The canonical helper finds the focusable ancestor row when deciding whether a cell is interactive and marks the pointer measurement unusable. The stamped pointer and keyboard actions opened the correct record; the independent menu did not. Separate browser regressions verify row padding, Enter/Space, identity and menu behavior. |
| workflows/close-and-escape-share-dismissal-policy | acorn-ui | `5b9168d8-3235-4757-b9cd-1e4e7eb3392a` | unverified | No canonical helper. The existing chooser.cancel regression exercises both Close and Escape, no writes, and return to Add. |
| workflows/failed-load-is-not-shown-as-empty | acorn-ui | `1c1cf053-ab26-40d7-9b4a-db360261d03d` | pass | Selected lint or canonical probe completed. |
| layout/repeated-row-roles-share-edges | acorn-ui | `f337ae0b-54f8-4d53-ad78-d66b64044265` | unverified | No canonical helper. Independent browser measurements found aligned identity, description and action edges across rows, including missing descriptions. |
| information-clarity/destructive-action-names-target-and-consequence | acorn-ui | `55b1ae9a-5309-44ed-8d2b-ab4e3461b476` | unverified | Clef confidence 0.57 is below the 0.70 threshold, so this is not a pass or a change request. Its pass probability was 0.83. |
| information-clarity/error-names-failure-and-recovery | acorn-ui | `b25da72f-ce17-4b7c-b71d-3a4ed7b97cec` | unverified | Judged 2 examples: 0 failed, 1 passed, 1 unfinished. |
| information-clarity/no-repeated-meaning | acorn-ui | `c836dcfe-61cf-4a5c-a280-9b87fb0cc83e` | unverified | Judged 2 examples: 0 failed, 0 passed, 2 unfinished. |

### Copy examples

- Rejected membership change: “Couldn’t remove brand. Nothing was saved. The server didn’t accept the change.” with **Try again** passed the error/recovery judge.
- Failed catalog read: “Couldn’t load skills.” with **Retry loading skills** was inconclusive because of low model confidence.
- Bulk removal: the confirmation names all three skills, SDK Specialist, immediate membership removal, retention of the underlying skills and the unavailable item that cannot be added again. Its judge was inconclusive because of low model confidence.
- The default-table and rejected-change examples for repeated meaning included actual visible status text. Both were inconclusive because of low model confidence, rather than missing text.
- The omitted page description and absent repeated navigation heading are recorded as not applicable.

These are results for the captured examples, not a blanket copy pass. No rule was changed or repeatedly sampled to force a favorable grade.

## Reviewer checks

These are source/browser judgments, not Bugspray automated verdicts.

| Rule | Rule set | Revision | Reviewer result and evidence |
| --- | --- | --- | --- |
| composition/one-owner-per-responsibility | acorn-ui | `d95a1360-570b-42bd-9ad0-8f09e18516c5` | Pass — ResourceAssignment owns the table, identity, menu and selection Drawer. The host owns membership writes and companion details. The drawer has one title, Close control and body scroller. |
| composition/use-available-primitive | acorn-ui | `92498ce9-71ea-40ec-8eef-bf4b79f467b3` | Pass — native ResourceAssignment, Table, Tooltip, Menu/MenuItem and Drawer own presentation and interactions; no app CSS rebuilds them. |
| workflows/commit-has-one-named-scope | acorn-ui | `e1feffb1-cced-458c-bac4-0f1503dedea2` | Pass — Remove changes only this agent’s membership. Creation remains local until Create. Inspection and drawer dismissal make no writes; the existing reconciliation guards remain in P12. |
| workflows/inventory-required-behaviors-first | acorn-ui | `7d409a73-f986-449d-9d93-4bc8ef8d3a15` | Pass — reviewed assigned identity, descriptions, full-text search, sorting, availability consequences, approval, native selection, read-only mode, loading, rejected/unconfirmed writes, retry and focus return against P12/P13/P01/P07/P14/P16/P17 coverage. |
| workflows/preserve-context-on-return | acorn-ui | `0963e81b-a49e-4f8c-a692-daf3f69ecd94` | Pass — existing selected-search and companion state are retained; the exact identity opener receives focus after closing details, while row activation returns to the row. Native sort headers retain focus. |
| workflows/secondary-failure-keeps-authoritative-success | acorn-ui | `49120f5a-10ad-42a7-aa6c-3a414d1ffcfe` | Not applicable — see dismissal above. |
| composition/config-pages-use-stacked-fields | acorn-ui | `0d06b607-2ce2-4090-ba44-eedbd7659cbc` | Not applicable — see dismissal above. |
| information-clarity/default-exposure-is-earned | acorn-ui | `e58676a6-45f5-46d1-ac01-e1a9ab33f339` | Pass — identity and bounded descriptions support scanning. Availability consequences appear only where relevant. Full instructions and membership removal are available on demand. The generic autosave paragraph is removed. |
| layout/collapse-or-reflow-columns-at-narrow-widths | acorn-ui | `3794a1a7-7ac4-4cdd-83c1-12602c90b317` | Pass — descriptions hide as a column below 640px unless their sort is active; an entirely absent description column hides. Identity and actions remain reachable at 320/390/728px, availability consequences wrap, and narrow RTL was exercised. |

## Review limits and merge risk

The descriptor was passed unchanged from the hosted detection settings. It detects Acorn examples inside the lint consumer test and does not infer the native Table/Menu/Drawer internals inside the compiled package patch. The review therefore also inspected the native patch and exercised its consumers directly.

Standards review found no unresolved source defect. No tracker issue was supplied; the scope was checked against the user’s explicit table, drawer, copy and lint requests. Membership persistence, reconciliation, permissions and destructive-record deletion paths are unchanged. The main risk is the shared native ResourceAssignment change, so creation, editing, parent relationships, inspection, approval and read-only consumers are included in regression coverage. Only three native payload files change beyond the existing residual patch: ResourceAssignment implementation, declarations and native styles.

This review does not certify a deployed Auth0/Core integration. Merge remains subject to the repository’s current required checks on the final PR head.
