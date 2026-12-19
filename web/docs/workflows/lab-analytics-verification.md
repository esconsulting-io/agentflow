# Topic Analytics verification

Worktree branch `andy-codex/admin-surfaces-analytics-20261120`. Standalone base `72e00daa44a814eea4d0e6f4eb568330482d4cbd`. The [execution plan](lab-analytics-execution-plan.md) records source revisions, behavior IDs and observable workflows. The [browser spec](../../tests/browser/lab-analytics.spec.ts) verifies 15 behavior IDs through 20 local cases.

## Implementation decisions

- Analytics remains tenant-wide while an independently authorized administrator changes the active product or scope. The read uses a current Auth0 bearer, the selected tenant header when applicable, and the date bounds. The app checks for the Core admin grant in standard Auth0 permissions, the pinned default AgentFlow and legacy Syncly permission claims, or the default AgentFlow custom claim. A standalone tenant picker also requires the server-listed admin role for that tenant. Core verifies the bearer and authorizes the report.
- The response is read-only. The app validates calendar weeks, coverage, topic identity and counts before exposing data or links. Range changes, context changes and departure cancel pending reads. Late reads are fenced even if the transport completes after cancellation.
- The native Acorn chart supports value inspection and has no public point-activation binding. Topic totals, the selected trend week, and positive or negative rating values use adjacent, keyboard-accessible Explorer links. On narrow plots the tables retain the complete labels, units and values.
- The signed-out entry returns to the exact Analytics path through the existing Auth0 callback. URL changes to Explorer filters retain workspace context without looking like a tenant change.
- Explorer receives `topicId`, `createdFrom` inclusive, `createdBefore` exclusive and optional `feedback`. Local Analytics tests assert navigation and the exact query. The Explorer domain owns applying those filters to its mounted catalog.

## Local automated evidence

| Check | Result |
| --- | --- |
| Playwright baseline before app changes | **14 failures**. New workflows had no mounted Analytics page, and the preview Lab menu had no Analytics link. The invalid-workspace assertion also stopped at the baseline Auth0 return-path gate. It passes through the real workspace guard after the route is registered. |
| Analytics Playwright | **20 passed** on Chromium with synthetic Auth0/Core responses and the normal workspace shell. Coverage includes both standalone tenant selection hosts, a direct member denial, server denial, invalid workspace, range and hierarchy changes during an in-flight read, and all three drilldown types. |
| Existing browser regressions plus Analytics | **75 passed** across Analytics, Agent Lab, workspace scope, Auth0 security, tenant access, and standalone access. |
| Local UI probes | **2 passed** on the final rendered page. Evidence is linked in the review below. |
| `pnpm test` | **1,023 passed**, including nine Analytics units. |
| `pnpm run lint` | ESLint and Stylelint passed. |
| `pnpm run build` | Vue typecheck and Vite build passed. Vite reported its large-chunk warning. |

The baseline group covered the missing report lifecycle in one test. The final spec gives loading, malformed-response error, retry and unsupported capability separate assertions and Behavior IDs. It also covers extra tenant and request-order combinations.

Browser runs used Node 24.15.0 and `AGENTFLOW_LOCAL_TEST_PORT=5813`. The worktree used the existing SDK and Acorn pins.

## Integrated Analytics and Explorer verification

**Local verification passed** on integration commit `92268c52c26e6b26e607382a91629c3b987c679e`. Chromium exercised the mounted Analytics and Explorer pages with synthetic Auth0 and Core responses. For each administrator drilldown, the test checked the Explorer URL, displayed filters, outgoing conversation-list request, and returned rows.

| Check | Result |
| --- | --- |
| Topic total | Explorer applied the selected topic and the full report period. Conversations assigned to another topic were excluded. |
| Weekly trend | Explorer applied the selected topic and clipped the first and last partial weeks to the report period. Records at the UTC start were included and records at the exclusive UTC end were excluded. |
| Feedback | Positive and negative links each applied the selected topic, full report period, and corresponding feedback filter. Explorer displayed only the matching conversations. |
| Tenant and hierarchy | The Analytics report and Explorer list requests used the verified tenant. Explorer sent `scope=tenant` without hierarchy headers and retained the nested workspace selection in the URL. |
| Tenant-admin access | A signed member and a member of the selected tenant opening a drilldown directly were denied before any conversation-list request. A simulated Core `403` during Explorer authorization also kept the list closed. |

The integrated run passed **43 browser tests**, **1,041 unit tests**, ESLint, Stylelint, and the Vue typecheck and Vite build.

## Local review of the rendered screen

The required UI review used the `agentflow-standalone` project’s read-only change-detection settings and design rule sets. Acorn lint detection resolved `0.87.0`. The hosted rule trace and judge submission require a persisted write. The observations below are local results, with hosted verdicts unverified.

| Rule or review area | Local result |
| --- | --- |
| Acorn `layout/no-workspace-horizontal-overflow`, revision `7de4c68e-4c9d-4f28-8849-847f50a1efd1` | Canonical probe passed at 360 px. The report body also fit at that width in RTL. |
| Acorn `workflows/failed-load-is-not-shown-as-empty`, revision `1c1cf053-ab26-40d7-9b4a-db360261d03d` | Canonical probe aborted the report request. The error and Retry appeared, and the classification empty state stayed hidden. |
| Acorn `layout/collapse-or-reflow-columns-at-narrow-widths`, revision `3794a1a7-7ac4-4cdd-83c1-12602c90b317` | After adjusting label density and allowing feedback headers to wrap, both rating columns fit at 360 px in LTR and RTL. |
| Acorn `visual-design/keyboard-focus-is-visible`, revision `d1e0d3f0-aaab-4308-ac5b-ba49206ad3ad` | Local checks observed range focus, Escape returning focus, keyboard selection of share, and keyboard activation of Retry and a topic link. The probe kit has no canonical helper for this rule. |
| Layout, components and copy | One `Analytics` page title remains across result states. The shell identifies Agent Lab. Tenant-wide coverage appears next to the range. Acorn owns the charts, menus, inputs and table link treatment. Synthetic runs raised no page or Acorn diagnostics in the rendered preview. |

The summary tables expose cell links. Whole-row mutation, destructive actions, editable-field validation, and dismissal of record editors are outside this report. The review used a separate pass by the implementation agent.

[Desktop report](assets/lab-analytics-2026-11-20/report-wide.png) · [360 px report](assets/lab-analytics-2026-11-20/report-narrow.png) · [360 px trend share](assets/lab-analytics-2026-11-20/trends-narrow.png) · [360 px feedback share](assets/lab-analytics-2026-11-20/feedback-narrow.png) · [Canonical probe output](assets/lab-analytics-2026-11-20/local-probes.json)

## Connected verification

**Deployed verification is pending.** Connected Auth0 and Core checks require an approved non-production deployment with the versioned topic analytics route, an admin and a member identity, two tenant memberships for isolation checks, and conversations with known UTC timestamps, assigned topics and ratings. Verify the same tenant-wide values at tenant and nested selections. Open each Analytics link in the deployed Explorer and compare the filtered results to those records. Confirm that the member and wrong-tenant requests remain closed. Check optional unclassified totals where the deployed service returns them.
