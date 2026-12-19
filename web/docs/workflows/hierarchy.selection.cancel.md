# Cancel a product and scope change

Behavior `hierarchy.selection.cancel`, parent `HIER-02`, planned browser test `e2e/hierarchy.selection.cancel`.

The [inventory](../behaviors.json) is canonical. The user authorized main-app integration of the established interaction on 2026-11-09. Definition is `reviewed`, preview/approval are `approved`, implementation is `implemented_pending_connected_verification`, connected E2E is `unverified`, and human QA remains `not_started`. The local checks below do not establish a connected pass.

## Behavior

The user dismisses an uncommitted product/scope selection. The selector closes without changing the active product, scope path, current page, or authenticated tenant.

- Cancel, outside dismissal, and Escape close the scope picker without applying the draft.
- Escape first closes an open child Select popup; a subsequent Escape can close the scope picker.
- Reopening starts from the active selection, discarding cancelled edits; focus returns to the context control when appropriate.

## Reference preview

[Open the shell preview](http://127.0.0.1:5187/). The [scope switcher](../previews/shell.navigation.area.open/ScopeSwitcher.vue) sits beneath Demo workspace in the shared navigation context, and in the navigation drawer on narrow screens. It uses Acorn Popover, Select, Button, and Stack with [fictitious hierarchy records](../previews/shell.navigation.area.open/scope-fixtures.ts). The native directory contract supplies an ordered metadata chain and stable record IDs; Department and Team are illustrative fixture labels, not a required customer hierarchy.

In the historical preview, choose Product, optionally narrow through the available levels, then Apply context. Choices are drafts until applied. Cancel or dismiss to retain the current selection. Product level means the product-root context, not an all-descendants aggregation. Selection stays in memory across local page/area navigation and resets on reload; persistence and URL restoration are separate workflows.

[Historical preview evidence](../../PROJECT_PLAN.md#scope-switching-in-the-shell-preview) records the reference interaction. The [main-app integration record](../../PROJECT_PLAN.md#scope-switching-integrated-into-the-main-app-2026-11-09) supersedes the preview-only implementation boundary and records actual SDK wiring, resource contracts and remaining connected acceptance.

## Combination coverage

- dismissal: Cancel; Escape; outside pointer
- draft: changed product; ancestor; leaf

Planned assertions for the connected mapping (local coverage recorded below):

1. Cancel a scope change and verify the original active context and page.
2. Dismiss a product change, reopen, and verify the draft starts at the active selection.
3. Verify nested-popup Escape handling and focus recovery.

Local browser checks use the real main app and installed SDK with synthetic external HTTP/authentication. They do not verify deployed tenant authorization, Honeycomb persistence or backend isolation. See the plan's resource-contract matrix; Explorer and tenant-global catalogs are not claimed to become hierarchy-filtered.

## Main-app implementation and local evidence (2026-11-09)

The native controlled Acorn Popover owns Escape/outside dismissal and focus return. Closing unmounts the draft form, aborts its directory/authorization request and invalidates the request revision. Reopening reloads from the accepted context. A child Select consumes the first Escape. Apply closes the picker before the shell's dirty-edit decision; Keep editing cancels the pending context change while preserving the agent draft.

`local/hierarchy.selection.cancel` in `tests/browser/workspace-scope.spec.ts` exercises Cancel, nested Escape and outside dismissal, checking active context, discarded drafts and applicable trigger focus recovery. A supporting case cancels during a held server path resolution and confirms the route, label and data do not commit when the response arrives. The dirty-edit scenario confirms Keep editing and failed saves retain the active context.

The final local run passed **84 Node tests**, **153 browser checks** (including **11** switcher scenarios), and the Vue/Worker/client production build on **Node 22.23.4**. Chrome inspection used the actual main app at `http://127.0.0.1:5198/configuration/agents`, with [desktop evidence](../evidence/scope-switcher/main-app-desktop.png); browser checks also reach Apply at 320 × 568 without document-width overflow. The broad suite logs Agent Lab ResizeObserver notification warnings; the focused cross-area switcher check is warning/error free. Build bundle/import advisories are recorded in the plan.

Connected Honeycomb/Auth0 acceptance was not run: no non-production base URL/local connection file is configured and the guarded prerequisite check stops without network access. The stable planned `e2e/hierarchy.selection.cancel` mapping remains unverified; local tests are distinct from that connected mapping. No provisioning, deployment or merge was performed.
