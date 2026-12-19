# Open the Integrations tab


Behavior `tool.catalog.tab.integrations.open`, parent `TOOL-01`, planned browser definition `e2e/tool.catalog.tab.integrations.open`. The [inventory](../behaviors.json) is canonical. Definition reviewed. The user approved option A, with only tabs in the surface header. The local Acorn UI is built in the explicitly labeled demo workspace; connected E2E is unverified. Live implementation Goals and human QA have not started.

## Behavior

A user selects the Integrations tab on the Tools page. The Integrations tab is selected in a tabs-only Tools surface header; its table and corresponding Add button appear in the body below.

- Applies to the Tools page under Agent Configuration, not the tools assigned to an individual agent.
- The active tenant and product/scope context are retained; selecting a tab does not establish live authorization or change scope.
- Local previews use fictitious records. SDK operations, permissions, and resource-specific scope support remain unverified.
- Only the selected panel is visible. Tab selection is keyboard accessible and the search and sort choices for other tabs are retained.
- The surface header contains only the three tabs, without a visible page title, breadcrumb, description, search, or Add action. A hidden heading outside the header names the Tools page.
- Add remains visible and disabled while CRUD is deferred; the button describes its unavailability without invoking a mutation.

## Preview and verification

[Tools preview](../../prototypes/tools/index.html), option(s) A, B, C. The [project record](../../PROJECT_PLAN.md#tools-page-low-fidelity-options) separates source behavior from proposed standalone behavior and records the preview’s limits. Exercise this action separately in each applicable option and verify the stated outcome.

Planned combinations: active section: Tools, MCPs, Integrations. Exercise each of the three sections independently.

These local fixture interactions do not establish a live SDK contract or authenticated scope authorization. The mapped connected browser definition remains future work. CRUD behaviors retain their existing IDs and are deferred.

## Approved option A in the app

[Open the Acorn implementation](http://127.0.0.1:5198/configuration/tools). The page uses Acorn Tabs, SurfaceHeader, Table, SearchInput/Input, Badge, Button, Box, Stack, LoadingIndicator, and EmptyState. Header tab selection follows the shared route history without moving keyboard focus away from the tab. The table reads demo-only JSON through an abortable repository; this does not verify live SDK access, tenant authorization, or selected-scope filtering.

Local coverage lives in `tests/browser/tools.spec.ts` and `tests/tools-catalog.test.ts`. The planned `e2e/tool.catalog.tab.integrations.open` mapping remains a future connected definition, not a claim that these fixture checks are connected E2E.
