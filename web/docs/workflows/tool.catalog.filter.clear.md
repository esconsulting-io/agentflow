# The active section’s group and status filters return to All, retaining the current search

Behavior `tool.catalog.filter.clear`, parent `TOOL-01`, planned browser definition `e2e/tool.catalog.filter.clear`. The [inventory](../behaviors.json) is canonical. Definition reviewed by the author; preview ready for user review; approval pending. Implementation, connected E2E, and human QA have not started.

## Behavior

A user selects Reset in the filter-sidebar preview. The active section’s group and status filters return to All, retaining the current search.

- Applies to the Tools page under Agent Configuration, not the tools assigned to an individual agent.
- The active tenant and product/scope context are retained; selecting a tab does not establish live authorization or change scope.
- Local previews use fictitious records. SDK operations, permissions, and resource-specific scope support remain unverified.
- Other sections retain their own filter choices.

## Preview and verification

[Tools preview](../../prototypes/tools/index.html), option(s) C. The [project record](../../PROJECT_PLAN.md#tools-page-low-fidelity-options) separates source behavior from proposed standalone behavior and records the preview’s limits. Exercise this action separately in each applicable option and verify the stated outcome.

Planned combinations: active section: Tools, MCPs, Integrations. Exercise each of the three sections independently.

These local fixture interactions do not establish a live SDK contract or authenticated scope authorization. The mapped connected browser definition remains future work. CRUD behaviors retain their existing IDs and are deferred.
