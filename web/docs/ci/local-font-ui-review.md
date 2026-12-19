# Local font delivery UI review

Screen: `/configuration/cost`. Trace: `trc_778f50b0378145739e72bd790c17cb27`. All nine selected lint rules and the canonical 360px overflow probe passed. Five unrelated rules were dismissed with the recorded reasons. No rule was changed or waived.

| Tier | Rule set | Rule | Revision | Result | Evidence / scope |
|---|---|---|---|---|---|
| lint | agentflow-standalone-app | standalone/app-css-geometry-only | 3a5f7fb5-064a-4f2b-bd54-d2ac70279042 | pass | The agent's stylelint run reported none of property-disallowed-list, declaration-property-value-allowed-list. |
| lint | agentflow-standalone-app | standalone/approved-palette-only | 31914dae-2339-4b0d-84cd-00d094bfe98a | pass | The agent's stylelint run reported none of color-no-hex, color-named, function-disallowed-list. |
| lint | agentflow-standalone-app | standalone/no-app-interaction-states | a78deba3-b9b9-4c38-8a7d-26474a6ef4ea | pass | The agent's stylelint run reported none of selector-pseudo-class-disallowed-list. |
| lint | agentflow-standalone-app | standalone/no-control-restyling | eba866cd-3bd0-40db-ac18-4a73a8717b18 | pass | The agent's stylelint run reported none of selector-disallowed-list. |
| lint | acorn-ui | visual-design/approved-palette-only | 6c0dba81-86db-40d1-89e0-e185df631f9b | pass | The agent's stylelint run reported none of acorn/no-raw-color. |
| lint | acorn-ui | visual-design/no-component-internal-overrides | 49220ce8-592d-42ab-8430-11ccee3e8a07 | pass | The agent's stylelint run reported none of acorn/no-component-internal-selectors. |
| lint | acorn-ui | visual-design/only-published-acorn-tokens | deb23bb1-b743-4713-8f0a-a5b24d0ea0f8 | pass | The agent's stylelint run reported none of acorn/known-tokens. |
| lint | acorn-ui | visual-design/spacing-uses-named-scale | 29abb6c2-c45b-4838-98bb-00035fbe7305 | pass | The agent's stylelint run reported none of acorn/spacing-named-scale. |
| lint | agentflow-standalone-app | standalone/spacing-scale-only | eda9b3e7-7e6d-4691-b5ac-ff9342d117b9 | pass | The agent's stylelint run reported none of declaration-property-value-allowed-list. |
| probe | acorn-ui | visual-design/keyboard-focus-is-visible | d1e0d3f0-aaab-4308-ac5b-ba49206ad3ad | not_applicable | Dismissed by the agent: Only the stylesheet URL and font-face asset delivery change; the font bytes are identical, with no focus selectors, outlines, control markup or keyboard handlers changed. |
| agent | acorn-ui | composition/use-available-primitive | 92498ce9-71ea-40ec-8eef-bf4b79f467b3 | not_applicable | Dismissed by the agent: The diff adds no controls or presentation primitives; it serves the existing font bytes locally. |
| agent | acorn-ui | workflows/inventory-required-behaviors-first | 7d409a73-f986-449d-9d93-4bc8ef8d3a15 | not_applicable | Dismissed by the agent: The change preserves all original font families, weights and Unicode subsets byte-for-byte; no information, action, commit, feedback, recovery or keyboard behavior changes. |
| agent | acorn-ui | workflows/secondary-failure-keeps-authoritative-success | 49120f5a-10ad-42a7-aa6c-3a414d1ffcfe | not_applicable | Dismissed by the agent: No mutation, notification or success/recovery handler is changed; only font asset delivery changes. |
| agent | agentflow-standalone-app | standalone/alerts-use-component-state-or-inline-alert | ad1db386-2f19-4203-83f9-17d87775a136 | not_applicable | Dismissed by the agent: The diff changes no warnings, errors, blockers, alerts or related controls. |
| probe | acorn-ui | layout/no-workspace-horizontal-overflow | 7de4c68e-4c9d-4f28-8849-847f50a1efd1 | pass | Canonical no-horizontal-overflow helper: before=false, after=false at360px. |
