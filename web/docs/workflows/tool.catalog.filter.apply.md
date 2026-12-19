# Only records matching both selected filters and the current search remain

Behavior `tool.catalog.filter.apply`, parent `TOOL-01`, planned browser definition `e2e/tool.catalog.filter.apply`. The [inventory](../behaviors.json) is canonical. Definition reviewed by the author; preview ready for user review; approval pending. Implementation, connected E2E, and human QA have not started.

## Behavior

A user chooses a group or status filter in the filter-sidebar preview. Only records matching both selected filters and the current search remain.

- Applies to the Tools page under Agent Configuration, not the tools assigned to an individual agent.
- The active tenant and product/scope context are retained; selecting a tab does not establish live authorization or change scope.
- Local previews use fictitious records. SDK operations, permissions, and resource-specific scope support remain unverified.
- Filters are specific to each tab and retain their choices when switching sections.
- MCPs groups by credential scope and filters server status. Integrations groups by installation state and filters connection-test result.

## Preview and verification

[Tools preview](../../prototypes/tools/index.html), option(s) C. The [project record](../../PROJECT_PLAN.md#tools-page-low-fidelity-options) separates source behavior from proposed standalone behavior and records the preview’s limits. Exercise this action separately in each applicable option and verify the stated outcome.

Planned combinations: section: Tools, MCPs, Integrations, filter: group, status, both, search: absent, present. Exercise each filter alone and together, including combinations with no matches and combinations narrowed by search.

These local fixture interactions do not establish a live SDK contract or authenticated scope authorization. The mapped connected browser definition remains future work. CRUD behaviors retain their existing IDs and are deferred.
