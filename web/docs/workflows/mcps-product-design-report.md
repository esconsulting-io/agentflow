# MCPs product-design assessment and remediation

## Corrected assessment before fixes

**C+ · 76.9/100.** This supersedes the earlier 78.9/100 chat assessment. That assessment identified a custom search-field arrangement but missed the enclosing Collection contract. Collection owns catalog identity, native search, management actions and result presentation around a supplied table. Rebuilding that main surface caps the component group at 59/100. MCP-07 replaces the narrower FormField finding; it is not a second penalty for the same toolbar.

The original rendered evidence reviewed the dirty workspace based on `c2472b9`, using preview runtime (`mode: preview`, `agentflow.enabled: false`) and synthetic MCP fixtures at 1440px and 390px. Fixes are isolated from the dirty workspace and started from published `main` at `8983a1e`, with its locked Acorn 0.85.0 packages. The branch integrates subsequent table-guidance changes from `6b7e3f2` and reuses their shared record identity and native Table patch. Historical fixture passes do not establish live authorization or current production behavior.

| Native group | Criterion points | Weight | Contribution |
| --- | --- | --- | --- |
| Follow good visual design practices | Color 30/30; spacing 25/25; typography 22/25; CSS discipline 20/20 = 97/100 | 25% | 24.25 |
| Make the workflow easy to complete | Workflow fit 21/30; context preservation 17/25; commit model 17/20; risk handling 13/15; escalation 7/10 = 75/100 | 20% | 15.00 |
| Use the right components and compose them correctly | Right component 28/40; composition 21/40; reuse 10/20 = 59/100 | 25% | 14.75 |
| Make the layout work in its available space | Shell/structure 22/30; chrome 18/25; scroll/split model 14/25; states/regions 16/20 = 70/100 | 20% | 14.00 |
| Write clearly and show information when it is needed | Primary value/action 16/20; scanability 22/25; copy economy 20/20; non-duplication 15/15; progressive disclosure 16/20 = 89/100 | 10% | 8.90 |
| Total | All five groups retained | 100% | 76.90 |

MCP-01 limits workflow fit and escalation to C; MCP-07 applies the reconstructed-main-surface ceiling. Other deductions cover focus loss, missing field feedback, clipped names and recovery that requires discarding a draft. Project checks carry no additional weights.

## Findings to resolve

- **MCP-07 · P2:** Adopt Collection for the installed-server catalog instead of the custom search/action arrangement. Keep the hosted-provider catalog separate. Source: `src/components/tools/ToolsCatalogTable.vue`.
- **MCP-01 · P2:** Use the native companion-only view for narrow MCP editing and contain long panel titles. A long name at 200% text grew a 713px header in a 422px panel. Sources: `AgentsWorkspace.vue`, `McpServerPanel.vue`.
- **MCP-02 · P2:** Restore the actual Close control after Keep editing, including shadow-root controls. Source: `McpServerPanel.vue`.
- **MCP-03 · P2:** Return keyboard focus to a remaining header control or Add header after removing a header row. Source: `McpHeaderRows.vue`.
- **MCP-04 · P2:** Explain HTTPS/name requirements; associate icon, endpoint, server and header errors with their fields and focus the invalid control. Sources: `McpServerPanel.vue`, `McpHeaderRows.vue`.
- **MCP-05 · P2:** Preserve a single-line table identity while allowing full unbroken names to wrap in its tooltip and remain available in details.
- **MCP-06 · P2:** Retry a saved-tools read locally without closing the server, losing a draft, or running a remote Test. Sources: `McpToolsSection.vue`, `useMcpDiscovery.ts`.
- **Optional polish:** Format token expiry for people while retaining its exact timestamp on demand.

## Composition contract for the application wrapper

1. **Job and consumer:** `ToolsRecordsCollection` composes the installed MCP and Integrations catalogs inside `ToolsCatalogTable`. Users search, inspect and add records. Saved-state verification appears only for an unconfirmed operation.
2. **API reasons:** Passed rows, query, request state and permissions describe existing host-owned state. Events request query, sort, retry, add and selection. They do not implement transport or mutations.
3. **Owners:** Acorn Collection owns collection identity/search/actions/results. Acorn Table owns table presentation/scrolling. The app supplies record content and keeps filtering, permissions, route selection, drafts and repository requests. Root SplitLayout owns pane visibility; Panel owns its editor regions.
4. **Reachable states:** Populated, loading, empty, no-results, read error/retry, read-only and pending actions; long names, narrow layout, RTL and enlarged text. The independent hosted-provider catalog remains separately available.
5. **Acceptance evidence:** Existing MCP behavior checks plus focused browser regressions for Collection, header focus, field errors, retry without draft loss, and long-title reachability. Final results and remaining limits are recorded below after verification.

## Project checks and limits

Required checks cover native components and preset ownership; form labels and validation; table sorting/numeric alignment/full names; loading/empty/no-match/error/recovery; keyboard focus and enlarged text; credential masking and clearing; distinct save/test scopes; OAuth context return; removal and unsaved decisions. Existing MCP rows do not have row action menus, so those menu-specific checks are not applicable. Real provider OAuth, connected backend authorization, screen-reader speech and forced colors remain unverified. Formal approvals are not inferred from fixtures; the draft registry's selected-import description conflicts with the mounted workflow's Test plus read-only imported markers.

## Verified remediation

All seven findings are resolved in the remediation change:

| Finding | Result | Delivered behavior and evidence |
| --- | --- | --- |
| MCP-07 | Pass | `ToolsRecordsCollection.vue` uses the installed Collection's native search, actions, row activation and result contract around its supported regular Table. MCPs and Integrations share this composition. The hosted catalog remains independent. Five focused regressions failed before remediation; all pass afterward. |
| MCP-01 | Pass | Root SplitLayout switches narrow MCP editing to its native companion view. Supplied panel titles truncate; full values remain in the labeled Display name control. A 390px viewport at 200% text retains reachable form fields and footer actions. |
| MCP-02 | Pass | The dismiss handler captures the deepest active control. Existing Keep editing / Escape / discard checks restore usable focus and preserve or clear drafts as requested. |
| MCP-03 | Pass | Removing a header focuses a remaining header input after the row update. |
| MCP-04 | Pass | ConfigurationForm owns associated server-field errors and requirements. Header errors use FormField and focus the affected input. Invalid submissions send no write. |
| MCP-05 | Pass | Record identities stay single-line; tooltips appear only when names are actually truncated, and full tooltip values wrap unbroken content. Closed tooltip visibility remains owned by Tooltip. |
| MCP-06 | Pass | Retry saved tools repeats only the stored read, retains unsaved settings and masked header drafts, and does not run Test. A pending saved read prevents a concurrent Test from being overwritten by its result. |
| Optional expiry polish | Pass | A readable local date/time appears beside an exact ISO timestamp disclosure. |

Native Acorn 0.85 Collection requires one regular Table; it does not accept DataTable as its supplied table. The implementation uses that supported contract. Numeric headers/cells retain their semantic markers; the shared Table patch now owns numeric alignment and identity density. MCP record content uses the shared TableRecordIdentity helper; its supplied tooltip content wraps unbroken values. Rows lacking server detail metadata remain read-only rather than opening an accidental create form.

The final local pass used Node 24.15.0, the frozen lockfile, Chromium, port 5192 and explicit preview identity/API fixtures. It passed **117 browser checks** covering MCP installation/settings/OAuth/discovery/removal, native state presentation, catalog search/sorting, shared workspace/draft isolation and the cross-app table rules. **274 unit tests passed**, and the production typecheck/build passed. No Acorn or Vue warnings were observed in the final browser pass. Existing tests were updated for native Collection's correctly capitalized MCP labels, retained search during loading and semantic record headers.

The screenshots below document the initial remediation pass, not historical approval evidence. Subsequent preview corrections give descriptions separate columns, enable native row activation in MCPs and Integrations, remove routine Refresh controls, and show record-name tooltips only for rendered truncation.

- [Installed-server Collection](mcps-design-evidence/collection-wide.png)
- [Narrow editor at 200% text](mcps-design-evidence/editor-narrow-200.png)

The **76.9/100 grade above describes the corrected original assessment**, not the remediated revision. These results close its findings; test passes alone are not presented as a new whole-experience numeric grade. Real-provider OAuth, connected authorization, assistive-technology speech, forced colors and formal requirements approvals retain their stated Unverified limits. No provider credentials or connected-service mutations were used.

Integration verification: after `main` advanced to `6b7e3f2`, the branch incorporated its table-guidance changes, reused TableRecordIdentity, and reran all 117 scoped browser checks plus 274 unit tests and the production build successfully. The superseded pre-integration 775-test GitHub run was canceled. GitHub reports no required status checks for this unprotected branch; a completed full-suite CI result is not claimed.
