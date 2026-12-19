# Close tool details

Behavior `tool.catalog.detail.close`, parent `TOOL-01`, planned connected browser definition `e2e/tool.catalog.detail.close`. The [inventory](../behaviors.json) is canonical. The user directly requested implementation of this read-only interaction. The local UI is ready for review; connected verification and human QA remain unverified.

## Behavior

A user closes the selected tool’s detail panel. The catalog fills the work area again and focus returns to the selected tool’s name button, or to search if that row is no longer displayed.

- The panel’s Close button and unconsumed Escape in the detail panel dismiss it.
- The current search, sort, and list state remain unchanged.
- Changing to MCPs or Integrations clears tool selection without moving focus away from the selected tab.
- Details show already-loaded demo catalog data: name, description, availability, group, and stable tool ID. No separate detail request or mutation is made.
- Acorn SplitLayout owns resizing and narrow-container stacking; Acorn Panel owns its header, dismissal control, and body scrolling.
- MCP and integration detail workflows, CRUD, tool tests, live SDK access, tenant authorization, and scope filtering remain outside this change.

- The split is direct content of the MainWorkArea directly beneath AppLayout. The complete page, including its tabs-only SurfaceHeader and section navigation, stays in the primary pane; the companion begins at the top of that work area. The table or tab body does not own the split.

## Verification

Local browser coverage is in `tests/browser/tools.spec.ts`; it operates the real Vue app and Acorn controls using explicit demo data. The new row-click check first failed because the old implementation displayed no detail panel. The planned connected E2E mapping is unchanged by local test results.

The [project record](../../PROJECT_PLAN.md#tool-detail-split-panel) records composition and scope. [Open Tools](http://127.0.0.1:5198/configuration/tools), select a tool, and inspect its details beside the retained table.
