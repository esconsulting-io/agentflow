# Change a selected product or ancestor scope

Behavior `hierarchy.selection.switch-parent`, parent `HIER-03`, planned browser test `e2e/hierarchy.selection.switch-parent`.

The [inventory](../behaviors.json) is canonical. The user authorized main-app integration of the established interaction on 2026-11-09. Definition is `reviewed`, preview/approval are `approved`, implementation is `implemented_pending_connected_verification`, connected E2E is `unverified`, and human QA remains `not_started`. The local checks below do not establish a connected pass.

## Behavior

The user switches the selected product or ancestor scope. Descendant selections and affected cached data are cleared or reloaded; prior-scope data is not shown in the new scope.

- Changing a draft provider/product/ancestor immediately clears draft descendants, aborts superseded option requests and loads only current-parent choices.
- The active context remains unchanged until an authorized Apply and any dirty-edit decision complete; cancelling keeps the previous active context.
- Committing a different context aborts old catalog/detail/resource reads, clears old views and affected selections, and uses a new SDK repository with separate caches. Late old-scope results cannot repopulate the new view.

## Reference preview

[Open the shell preview](http://127.0.0.1:5187/). The [scope switcher](../previews/shell.navigation.area.open/ScopeSwitcher.vue) sits beneath Demo workspace in the shared navigation context, and in the navigation drawer on narrow screens. It uses Acorn Popover, Select, Button, and Stack with [fictitious hierarchy records](../previews/shell.navigation.area.open/scope-fixtures.ts). The native directory contract supplies an ordered metadata chain and stable record IDs; Department and Team are illustrative fixture labels, not a required customer hierarchy.

In the historical preview, choose Product, optionally narrow through the available levels, then Apply context. Choices are drafts until applied. Cancel or dismiss to retain the current selection. Product level means the product-root context, not an all-descendants aggregation. Selection stays in memory across local page/area navigation and resets on reload; persistence and URL restoration are separate workflows.

[Historical preview evidence](../../PROJECT_PLAN.md#scope-switching-in-the-shell-preview) records the reference interaction. The [main-app integration record](../../PROJECT_PLAN.md#scope-switching-integrated-into-the-main-app-2026-11-09) supersedes the preview-only implementation boundary and records actual SDK wiring, resource contracts and remaining connected acceptance.

## Combination coverage

- changed parent: product; intermediate scope
- completion: apply; cancel

Planned assertions for the connected mapping (local coverage recorded below):

1. Change an ancestor from a leaf selection and verify the child returns to parent level.
2. Switch products and verify no old-product descendants remain selectable.
3. Cancel and verify the original active context.
4. Verify late old-scope results cannot appear in a newly selected live context.

Local browser checks use the real main app and installed SDK with synthetic external HTTP/authentication. They do not verify deployed tenant authorization, Honeycomb persistence or backend isolation. See the plan's resource-contract matrix; Explorer and tenant-global catalogs are not claimed to become hierarchy-filtered.

## Main-app implementation and local evidence (2026-11-09)

Changing provider/product/ancestor trims draft choices and options immediately, aborts superseded child reads and loads only the new parent's children. Accepted context creates a fresh SDK repository without remounting the shell. `useAgentsWorkspace.ts` aborts catalog/detail/resource requests, clears their view state and checks request identities before accepting results. Tool/assignment/availability selection is reset at commit. A cancelled draft never touches the active repository.

`local/hierarchy.selection.switch-parent` in `tests/browser/workspace-scope.spec.ts` holds an old child-options response, switches products, completes the new parent selection and verifies old children cannot reappear. A separate held old-scope agent catalog verifies an observed request abort and no old rows after a new scope commits. The options/apply cases also cover intermediate resets and accepted product roots. The actual running main app was inspected after a demo leaf apply; ownership labels changed from local to inherited while the page remained open.

The final local run passed **84 Node tests**, **153 browser checks** (including **11** switcher scenarios), and the Vue/Worker/client production build on **Node 22.23.4**. Chrome inspection used the actual main app at `http://127.0.0.1:5198/configuration/agents`, with [desktop evidence](../evidence/scope-switcher/main-app-desktop.png); browser checks also reach Apply at 320 × 568 without document-width overflow. The broad suite logs Agent Lab ResizeObserver notification warnings; the focused cross-area switcher check is warning/error free. Build bundle/import advisories are recorded in the plan.

Connected Honeycomb/Auth0 acceptance was not run: no non-production base URL/local connection file is configured and the guarded prerequisite check stops without network access. The stable planned `e2e/hierarchy.selection.switch-parent` mapping remains unverified; local tests are distinct from that connected mapping. No provisioning, deployment or merge was performed.
