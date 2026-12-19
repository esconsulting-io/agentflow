# Load product and scope options

Behavior `hierarchy.options.load`, parent `HIER-02`, planned browser test `e2e/hierarchy.options.load`.

The [inventory](../behaviors.json) is canonical. The user authorized main-app integration of the established interaction on 2026-11-09. Definition is `reviewed`, preview/approval are `approved`, implementation is `implemented_pending_connected_verification`, connected E2E is `unverified`, and human QA remains `not_started`. The local checks below do not establish a connected pass.

## Behavior

The app loads selectable products and scope levels. The selector shows only hierarchy options available to the authenticated tenant and current parent selection.

- Live discovery uses the authenticated SDK admin scope directory and its tenant-admin authorization gate; demo records are available only in validated explicit preview mode.
- Provider and ordered level labels, stable IDs and parent-filtered options come from the directory; changing a draft parent aborts superseded reads and clears descendants.
- The shared picker is available in application Navigation custom content, the compact rail and the narrow-screen navigation drawer. Local synthetic SDK checks do not establish connected tenant isolation.

## Reference preview

[Open the shell preview](http://127.0.0.1:5187/). The [scope switcher](../previews/shell.navigation.area.open/ScopeSwitcher.vue) sits beneath Demo workspace in the shared navigation context, and in the navigation drawer on narrow screens. It uses Acorn Popover, Select, Button, and Stack with [fictitious hierarchy records](../previews/shell.navigation.area.open/scope-fixtures.ts). The native directory contract supplies an ordered metadata chain and stable record IDs; Department and Team are illustrative fixture labels, not a required customer hierarchy.

In the historical preview, choose Product, optionally narrow through the available levels, then Apply context. Choices are drafts until applied. Cancel or dismiss to retain the current selection. Product level means the product-root context, not an all-descendants aggregation. Selection stays in memory across local page/area navigation and resets on reload; persistence and URL restoration are separate workflows.

[Historical preview evidence](../../PROJECT_PLAN.md#scope-switching-in-the-shell-preview) records the reference interaction. The [main-app integration record](../../PROJECT_PLAN.md#scope-switching-integrated-into-the-main-app-2026-11-09) supersedes the preview-only implementation boundary and records actual SDK wiring, resource contracts and remaining connected acceptance.

## Combination coverage

- hierarchy depth: product; intermediate scope; leaf
- parent: different products; different ancestor scopes

Planned assertions for the connected mapping (local coverage recorded below):

1. Show configured labels and only current-parent options.
2. Switch products and ancestors; verify unrelated descendants disappear.
3. Verify authoritative tenant/permission filtering in the eventual connected test.

Local browser checks use the real main app and installed SDK with synthetic external HTTP/authentication. They do not verify deployed tenant authorization, Honeycomb persistence or backend isolation. See the plan's resource-contract matrix; Explorer and tenant-global catalogs are not claimed to become hierarchy-filtered.

## Main-app implementation and local evidence (2026-11-09)

`ScopePickerForm.vue` is shared by initial live entry and `WorkspaceScopeSwitcher.vue`. The control lives in `AgentsWorkspace.vue` Navigation custom content, its compact rail, and the narrow-screen drawer. `createSdkScopeDirectory` reads authenticated SDK admin providers/options; configured level/parent labels and stable values are validated, and each request includes current-parent IDs and selected ancestry. Every superseded request is aborted and revision guarded. Opening reloads authorized choices rather than using the reference preview tree.

`tests/browser/workspace-scope.spec.ts` contains `local/hierarchy.options.load` with a synthetic Product → Division → Squad chain, two products, different parents and their separate child lists. `tests/workspace-scope.test.ts` verifies the actual SDK request parameters and rejects a cross-parent response. Explicit preview uses the main app's compatible Atlas/Customer success demo adapter; existing auth/config tests prevent live fallback to demo.

The final local run passed **84 Node tests**, **153 browser checks** (including **11** switcher scenarios), and the Vue/Worker/client production build on **Node 22.23.4**. Chrome inspection used the actual main app at `http://127.0.0.1:5198/configuration/agents`, with [desktop evidence](../evidence/scope-switcher/main-app-desktop.png); browser checks also reach Apply at 320 × 568 without document-width overflow. The broad suite logs Agent Lab ResizeObserver notification warnings; the focused cross-area switcher check is warning/error free. Build bundle/import advisories are recorded in the plan.

Connected Honeycomb/Auth0 acceptance was not run: no non-production base URL/local connection file is configured and the guarded prerequisite check stops without network access. The stable planned `e2e/hierarchy.options.load` mapping remains unverified; local tests are distinct from that connected mapping. No provisioning, deployment or merge was performed.
