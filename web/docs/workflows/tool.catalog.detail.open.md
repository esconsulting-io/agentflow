# Open tool details beside the catalog

Behavior `tool.catalog.detail.open`, parent `TOOL-01`, planned connected browser definition `e2e/tool.catalog.detail.open`. The [inventory](../behaviors.json) is canonical. The user directly requested implementation of this read-only interaction. The local UI is ready for review; connected verification and human QA remain unverified.

## Behavior

A user clicks a tool row or activates its name button in the Tools catalog. The selected tool’s read-only details open in the companion panel of the main work area, with the catalog still visible.

- The Tools tab uses the record’s stable ID. Both enabled and disabled tools can be inspected.
- The detail heading receives focus. Native Enter/Space activation is supported through the name button.
- The tabs-only surface header, current search, sorting, and list scroll are retained.
- Modified clicks, nested interactive controls, and text selection do not activate the whole row.
- Details show already-loaded demo catalog data: name, description, availability, group, and stable tool ID. No separate detail request or mutation is made.
- Acorn SplitLayout owns resizing and narrow-container stacking; Acorn Panel owns its header, dismissal control, and body scrolling.
- MCP and integration detail workflows, CRUD, tool tests, live SDK access, tenant authorization, and scope filtering remain outside this change.

- The split is direct content of the MainWorkArea directly beneath AppLayout. The complete page, including its tabs-only SurfaceHeader and section navigation, stays in the primary pane; the companion begins at the top of that work area. The table or tab body does not own the split.

## Verification

Local browser coverage is in `tests/browser/tools.spec.ts`; it operates the real Vue app and Acorn controls using explicit demo data. The new row-click check first failed because the old implementation displayed no detail panel. The planned connected E2E mapping is unchanged by local test results.

The [project record](../../PROJECT_PLAN.md#tool-detail-split-panel) records composition and scope. [Open Tools](http://127.0.0.1:5198/configuration/tools), select a tool, and inspect its details beside the retained table.
