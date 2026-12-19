# Mentions delivery

The standalone app's Mentions placeholder is replaced with native catalog, saved detail, definition editing, saved-definition search, availability, deletion and manual creation workflows. Definitions and availability apply across the selected tenant. The selected product/scope remains part of request ownership and navigation safety; it does not turn these tenant-global endpoints into scoped writes.

The live entry injects the installed SDK adapter. Failed live reads never select the demo repository. Each operation captures and revalidates its authenticated principal, selected tenant, directory ancestry and management authority. Source projections stay private to authorized editors. Metadata, availability, deletion and creation use independent saved-state reads; uncertain outcomes retain their original operation rather than replaying a write or guessing a created ID from a matching name.

This ports the existing completed domain work into current app main without changing its SDK version or exact unpublished Acorn archives. The original shared checkout and its historical workflow records remain untouched. Data-source creation is still outside this manual-creation slice; no canonical approval or connected-test status is advanced.

## Integration corrections

- Give the split layout one real companion wrapper so the editor's Vue fragment does not lose native slot projection.
- Preserve a newer primary-pane focus target when confirmed last-row deletion closes the native split.
- Move dirty status into the form body and retain only actions in the native footer. Omit repeated state badges beside availability switches.
- Supply the existing canonical mention icon roles, including Tabler Checkbox through the app's established local path fallback.
- Extend the existing Elements patch for two observed resize feedback loops: Panel temporarily exposed empty header regions; Disclosure fed a one-layout-unit fractional inset difference back into intrinsic sizing. Native presentation stays with Acorn. Browser errors are asserted in both the SDK and preview suites.

## Verification

Node 22.23.4, pnpm 10.32.1, SDK 2.2.41-alpha.43356182732.1 and the exact Acorn candidate `63df19c` archives. The lockfile changes only the existing Elements patch checksum.

- 724 unit tests, build/typecheck and full ESLint/Stylelint passed after the native geometry and focus corrections.
- The final current-revision run passed all 286 selected browser cases in 3.0 minutes: 170 Mentions cases, all 94 Artifacts cases and 22 shared split/model-settings regressions. Source files were unchanged during the run (before/after digest `bb6860a3a40838ccb485c1d32bcbfc7848f911e860f6390a00ec670a6aef531d`). This includes the tenant-scope description and stronger full-footer viewport bounds.
- After incorporating actual merged main `72fd18e` (Chat marker cleanup), the combined source at `1d51b94` passed 728 units, build/typecheck, full lint and all 294 selected browser cases in 3.6 minutes. The browser run added eight Chat authoring cases to the 286-case set; source digests matched at `7195694bf9f1f57ee469b4c1563152912aa5db8d84ff515a66b9ebc0d66a8c78`. Subsequent delivery-note edits do not change application or test code.
- Earlier mixed runs remain mixed: the first 194-case run passed 193 with one focus failure; stronger preview error capture then passed 168/170 and exposed the separate Disclosure loop. Neither is represented as a green run.
- An intermediate run stopped on the first Artifacts case's two-second readiness assertion while other verification was running. Its cause was not established. That case passed unchanged in isolation, followed by the complete unchanged-source 286-case pass above.
- Native in-app browser inspection verified catalog → saved details → editor → changed draft → Clear, with the original saved description restored. Screenshots cover collection loading/empty/error, long content, narrow/short forms, recovery and creation. External Auth0/Core boundaries in these browser suites are explicit fixtures.
- The required pre-push UI descriptor was regenerated against merged main `72fd18e` for `/configuration/mentions`. It warned that no project change-detection settings were supplied and used only built-in Acorn component/surface detection. No hosted Bugspray tools are available in this chat, and the user previously instructed us to skip Bugspray. No configured rules were selected or dismissed and no trace or hosted verdict is claimed; those checks remain unverified. Independent native composition, action-only footers, switch labeling, focus, narrow geometry and rendered-state inspection passed, alongside full local lint.

Selected visual evidence: [catalog](mentions-delivery-2026-11-19/catalog-wide.png), [loading](mentions-delivery-2026-11-19/loading-narrow.png), [empty](mentions-delivery-2026-11-19/empty-narrow.png), [error](mentions-delivery-2026-11-19/error-narrow.png), [editor](mentions-delivery-2026-11-19/editor-short.png), [uncertain save](mentions-delivery-2026-11-19/recovery-short.png), [search](mentions-delivery-2026-11-19/search-narrow.png), [manual creation](mentions-delivery-2026-11-19/create-narrow.png).

## Backend compatibility boundary

Read-only inspection of the currently deployed [dev OpenAPI](https://api-dev.useagentflow.co/openapi.json) confirms the installed SDK's `key`, `is_enabled`, `enabled_only`, source-projection query and `/enabled` contract. Synthetic SDK tests verify that contract through the real installed client. No actual Mentions record was created, edited or deleted during this delivery; connected acceptance remains unverified.

The selected [Core alpha source `85c78de`](https://github.com/esconsulting-io/agentflow/blob/85c78deb2fa1bfcf4e41f627f2fae1ec01727562/app/endpoints/mention_types.py) instead uses `name`, `available`, `include_unavailable`, nullable editable source and catalog PATCH availability. The TypeScript SDK integration branch still exposes the older mention contract. This app slice does not claim compatibility with that newer Core contract, switch installed SDK lines or deploy Core. SDK alpha alignment and subsequent host adoption remain separate non-infrastructure work.
