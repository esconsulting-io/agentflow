# Apply a product and scope selection

Behavior `hierarchy.selection.apply`, parent `HIER-02`, planned browser test `e2e/hierarchy.selection.apply`.

The [inventory](../behaviors.json) is canonical. The user authorized main-app integration of the established interaction on 2026-11-09. Definition is `reviewed`, preview/approval are `approved`, implementation is `implemented_pending_connected_verification`, connected E2E is `unverified`, and human QA remains `not_started`. The local checks below do not establish a connected pass.

## Behavior

The user selects a product and a scope path. Subsequent supported SDK operations use the selected stable IDs and validated path.

- The authenticated tenant is unchanged. Live Apply requires a server-resolved target and full ancestry matching the draft plus an effective-configuration response for that same provider/path.
- Choices remain drafts until Apply context and any dirty-edit save/discard decision succeeds; Keep editing, save failure, denied or cancelled resolution leaves the active context unchanged.
- The selection may stop at tenant, product root, intermediate scope or leaf; product root does not promise an all-descendants aggregate.
- Accepted context and a fresh scoped repository commit together without remounting the shell. The current page and its query remain open; unavailable agent details show an unavailable state.
- Live provider/scopeType/scopeId parameters are retained across areas and reauthorized on reload; no browser-storage persistence is added. Preview selections and changes remain in memory and reset on reload.
- Resource families with verified scope contracts, including Explorer conversation reads, use the context as a filter. Tenant-global catalogs retain tenant-wide coverage.

## Reference preview

[Open the shell preview](http://127.0.0.1:5187/). The [scope switcher](../previews/shell.navigation.area.open/ScopeSwitcher.vue) sits beneath Demo workspace in the shared navigation context, and in the navigation drawer on narrow screens. It uses Acorn Popover, Select, Button, and Stack with [fictitious hierarchy records](../previews/shell.navigation.area.open/scope-fixtures.ts). The native directory contract supplies an ordered metadata chain and stable record IDs; Department and Team are illustrative fixture labels, not a required customer hierarchy.

In the historical preview, choose Product, optionally narrow through the available levels, then Apply context. Choices are drafts until applied. Cancel or dismiss to retain the current selection. Product level means the product-root context, not an all-descendants aggregation. Selection stays in memory across local page/area navigation and resets on reload; persistence and URL restoration are separate workflows.

[Historical preview evidence](../../PROJECT_PLAN.md#scope-switching-in-the-shell-preview) records the reference interaction. The [main-app integration record](../../PROJECT_PLAN.md#scope-switching-integrated-into-the-main-app-2026-11-09) supersedes the preview-only implementation boundary and records actual SDK wiring, resource contracts and remaining connected acceptance.

## Combination coverage

- selection depth: product root; intermediate scope; leaf
- area: Agent Lab; Agent Configuration; Agent Context

Planned assertions for the connected mapping (local coverage recorded below):

1. Apply intermediate/leaf selections and verify the label, preserved page/query and committed live scope parameters.
2. Navigate between areas and verify the same active selection.
3. Apply product-root context with no descendant selection.
4. Verify supported SDK operations receive the selected stable IDs in the eventual connected test.

Local browser checks use the real main app and installed SDK with synthetic external HTTP/authentication. They do not verify deployed tenant authorization, Honeycomb persistence or backend isolation. See the plan's resource-contract matrix; Explorer and tenant-global catalogs are not claimed to become hierarchy-filtered.

## Main-app implementation and local evidence (2026-11-09)

The shared form resolves the target through SDK admin `get_path`, validates the full draft ancestry and configured segment metadata, then requires effective configuration for the same provider/path. Only then does the shell request its existing dirty-edit decision. Keep editing or a failed save leaves the old context active; successful Save or Discard permits the context/repository/URL commit. The shell stays mounted and retains its current route/query; a record absent from the new catalog shows the existing unavailable state. Fresh SDK transports and repositories separate scope headers and caches.

`local/hierarchy.selection.apply` in `tests/browser/workspace-scope.spec.ts` applies leaf, intermediate and product-root selections, checks SDK headers, preserves the page/query, visits all three areas with retained live parameters, and reauthorizes on reload. Supporting cases cover Keep editing, failed Save, successful Save, Discard, denied/mismatched/cancelled Apply and live mobile access. The Node directory tests reject a changed ancestry or mismatched effective configuration. Supported tenant-level selection remains available independently of customer-tenant identity.

The final local run passed **84 Node tests**, **153 browser checks** (including **11** switcher scenarios), and the Vue/Worker/client production build on **Node 22.23.4**. Chrome inspection used the actual main app at `http://127.0.0.1:5198/configuration/agents`, with [desktop evidence](../evidence/scope-switcher/main-app-desktop.png); browser checks also reach Apply at 320 × 568 without document-width overflow. The broad suite logs Agent Lab ResizeObserver notification warnings; the focused cross-area switcher check is warning/error free. Build bundle/import advisories are recorded in the plan.

Connected Honeycomb/Auth0 acceptance was not run: no non-production base URL/local connection file is configured and the guarded prerequisite check stops without network access. The stable planned `e2e/hierarchy.selection.apply` mapping remains unverified; local tests are distinct from that connected mapping. No provisioning, deployment or merge was performed.
