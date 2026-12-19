# Explorer UI review

The repository’s `review-ui-before-push` skill was run locally against `/lab/explorer` using synthetic preview data. Bugspray project `agentflow-standalone` supplied its configured change detection and current rule revisions. The change descriptor detected table, collection, form and detail surfaces and Acorn lint 0.87.0. Hosted rule selection records a trace and hosted review submits evidence. Both are excluded by the local-only instruction. No hosted verdict or trace ID was produced.

## Rendered evidence

[Desktop catalog](catalog-desktop.png) · [Desktop review](review-desktop.png) · [360 px review](review-mobile.png) · [Local canonical probe observations](local-probes.json)

The wide catalog shows the sortable identity and updated columns, native filters and load-more action. The desktop companion preserves the list and opens a scrollable transcript. At 360 × 600, the companion fills the workspace, the first prompt and close control are visible, and Escape returns to the selected row. The list’s table scrolls inside its native owner. The app has no page-wide horizontal overflow. A linked detail closes to the owner filter when there is no originating row. The browser regressions also exercise keyboard pagination, browser Back and Forward, raw context availability, scope, role, stale responses and filter retention.

## Local rule observations

| Rule and revision | Tier | Result |
| --- | --- | --- |
| acorn-ui `workflows/actionable-row-opens-record` · `1b5f102a-9271-4107-8f8f-9e0676543e26` | Probe | Tab and Enter open the expected record. An explicit Owner cell click also opens it. The canonical hit test marked its pointer sample interactive, so pointer validation remains open at the probe level. Explorer has no independent in-cell action to test. |
| acorn-ui `composition/dismissal-returns-focus-to-opener` · `32143627-e392-41bd-8fbb-abb02d0a3185` | Probe | Close returns focus to the launch link. Escape and direct-link recovery were exercised independently. |
| acorn-ui `layout/no-workspace-horizontal-overflow` · `7de4c68e-4c9d-4f28-8849-847f50a1efd1` | Probe | The application has no horizontal overflow at desktop width or 360 px. |
| acorn-ui `workflows/failed-load-is-not-shown-as-empty` · `1c1cf053-ab26-40d7-9b4a-db360261d03d` | Probe | A real aborted fixture request shows the failure and Retry. The empty state stays hidden. |
| acorn-ui `information-clarity/disclosure-keyboard-and-focus` · `3dab79dc-a37c-45ee-8162-3fdcb76f21ff` | Probe | The regression opens the trace with Enter. This repository’s helper version has no matching canonical probe. |
| acorn-ui `layout/surface-actions-reachable-in-short-hosts` · `135daef0-4b28-4407-aedd-c5f8c312a3f3` | Probe | The close control and first prompt are in view in the 360 × 600 companion. The installed helpers have no matching probe. |
| acorn-ui `layout/repeated-row-roles-share-edges` · `f337ae0b-54f8-4d53-ad78-d66b64044265` | Probe | Columns line up in the desktop captures. The installed helpers have no matching probe. |
| acorn-ui `visual-design/keyboard-focus-is-visible` · `d1e0d3f0-aaab-4308-ac5b-ba49206ad3ad` | Probe | Keyboard entry and focus return are measured by browser assertions. A canonical visible-indicator verdict remains open. |
| acorn-ui `composition/one-owner-per-responsibility` · `d95a1360-570b-42bd-9ad0-8f09e18516c5` and `composition/use-available-primitive` · `92498ce9-71ea-40ec-8eef-bf4b79f467b3` | Agent | Acorn owns split, panel, table, filters, disclosure, and focus-control presentation. Explorer owns request scope, record state and navigation. |
| acorn-ui `layout/collapse-or-reflow-columns-at-narrow-widths` · `3794a1a7-7ac4-4cdd-83c1-12602c90b317` | Agent | Mobile uses a full companion and a separately scrollable catalog. Labels, statuses, dates and conversation navigation remain available. |
| acorn-ui `workflows/preserve-context-on-return` · `0963e81b-a49e-4f8c-a692-daf3f69ecd94` and `workflows/secondary-failure-keeps-authoritative-success` · `49120f5a-10ad-42a7-aa6c-3a414d1ffcfe` | Agent | Close and history preserve linked filters, and unavailable raw context leaves the authorized transcript visible. |
| acorn-ui `information-clarity/default-exposure-is-earned` · `e58676a6-45f5-46d1-ac01-e1a9ab33f339` and `information-clarity/essentials-stay-outside-disclosure` · `793e7c2c-b14d-4ea5-9da1-82abcf47d9dd` | Agent | Owner, agent, creation attribution and transcript are visible. The info disclosure fetches diagnostics when opened. Debug controls require a recorded capture. |
| acorn-ui action, description, error and navigation copy rules | Judge | Inspected the labeled controls, relevant tenant coverage, distinct error copy and active navigation locally. Hosted copy scores remain open. |
| acorn-ui and agentflow-standalone-app lint rules | Lint | Repository ESLint and Stylelint passed with no failing rules. |

Rules for destructive confirmation, invalid field disclosure, context-owned commits, repeated cell switches and form configuration are outside this read-only surface. The close button and Escape were checked on the companion. There are no drafts or destructive controls to apply the corresponding canonical guards to. The blocked next-page action is exercised by the delayed append case, which keeps a stale page response out after a filter change.
