# Acorn design lint

The app pins `@es-agentflow/acorn-ui-lint` at the same published **0.87.36** release as the runtime packages and enables its complete recommended ESLint and Stylelint configurations. This includes `acorn/supporting-copy-has-an-anchor` and `acorn/metadata-matches-header-scope`. The shared package owns its rule implementation and rule fixtures. The app keeps its stricter geometry, palette, interaction-state, inline-style and icon policies in the two root configs.

The app has two local ESLint plugins in `scripts/eslint/`. `standalone-ui` holds design rules that Acorn doesn't check yet; each one moves into Acorn and is deleted here once Acorn publishes it. `routed-views` checks views against the app's own route and composition registry, so it stays, and [acorn-onboarding.json](../acorn-onboarding.json) records why. Both share the template helpers in `vue-template.mjs`.

Install the lint package using the [app setup steps](../README.md#run-locally). The [lint package record](../docs/workflows/acorn-lint-candidate.json) records its release revision and registry integrity.

| Command | Behavior |
| --- | --- |
| `pnpm lint` | Check all app Vue/TypeScript source and CSS; either tool can fail the command. |
| `pnpm lint:js` / `pnpm lint:css` | Run one tool. |
| `pnpm lint:rules:test` | Exercise the installed package through the actual app configs: reject invalid Vue/CSS and accept the supported patterns. |

The existing frontend CI runs consumer checks and lint before building. Temporary shared-rule copies and their duplicate fixtures are removed. Rule messages cite the shared catalog or the app's [rule manifest](../.agents/skills/acorn-ui-product-design-extension/rules.json).

ESLint records existing loading feedback ownership violations in `eslint-suppressions.json` and rejects new violations above the recorded count for each file.

## Numeric table cells

`standalone-ui/require-numeric-cell-marker` checks recognizable numeric output in native table cells and Acorn DataTable slots. Add `data-acorn-table-numeric` to the cell or to the element around the complete displayed value, including its unit. For mixed DataTable slots, bind the marker only for numeric columns, for example `:data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined"`. The rule recognizes numeric literals, common formatters and numeric expressions, and locally resolvable numeric or end-aligned DataTable columns. Use the marker explicitly for values returned by opaque custom formatters or external column definitions.

## Description feedback

`standalone-ui/no-state-in-descriptions` reports loading, save and error feedback in description slots and props on page, collection, settings, and dialog surfaces. It checks recognizable status copy, status bindings it can resolve in the Vue file, and explicit alerts or live regions. Put feedback in the body or next to the affected control. Result descriptions such as `AcornViewResult` and record descriptions remain valid. Use rendered review for copy that comes from an external source or sits in ordinary markup styled like a description.

`standalone-ui/primary-button-is-last` checks the source order of peer Acorn Buttons with statically known variants, including the default primary variant and supplied menu or tooltip triggers. Review rendered groups with computed variants, generated actions, or CSS that changes visual order.

`standalone-ui/no-task-footer-dismissal` requires the shared task wrappers’ `footer-actions` slot and flags footer Cancel or Close controls that dismiss their surface. It also catches a redundant footer dismissal in a raw Acorn form dialog with an explicit header Close. The rule allows distinct confirmation choices. Browser checks verify computed labels, focus, scrolling and placement.

`standalone-ui/model-chip-inline-in-tables` requires `AcornModelChip` to use `presentation="inline"` inside native table cells and DataTable `#cell` slots. This removes the chip's background and padding in dense table content while preserving the pill presentation elsewhere.

## Routed composition reviews

[The route registry](../src/lib/routed-views.ts) records the Vue owner, semantic composition, placement, and named tabs. Analytics, Evaluations, Usage, and Cost use Acorn PageContent for the page title, shared controls, optional tabs, and body. MainWorkArea owns scrolling.

Run `node scripts/describe-ui-review.mjs --screen <route> --mapping-only` to inspect the route and tab mappings. Regenerate the [routed composition inventory](routed-compositions.md) with `node scripts/describe-ui-review.mjs --table > lint/routed-compositions.md`.

Register layouts with routed section navigation in [workspace-navigation.ts](../src/lib/workspace-navigation.ts). Pass the registered shell, active page, scoped link function, and main content to [WorkspaceSectionLayout](../src/components/WorkspaceSectionLayout.vue). The layout tags MainWorkArea and renders both SurfaceHeaders, the section links and icons, and the compact navigation toggle. Handle the `navigate` event in the route owner to apply its leave guards. Use the `section-navigation` slot for custom navigation and the `view-actions` slot for header controls. Supply a breadcrumb when the view has a parent. ESLint checks the shared navigation and header defaults. The page may repeat the view title in its inset body.

Review the shell and active page separately. For example, `/configuration/tools#agent-configuration-shell` reviews the Agent Configuration and Tools headers, active link, and compact navigation. `/configuration/tools` reviews the tabbed catalog. The review command returns the shell target in `composition.shell` for each registered destination.

### Collection filter columns

`standalone-ui/collection-filter-has-column` requires each filter field to have a matching column in the full set configured for an Acorn DataTable inside a Collection or an Acorn ResourceAssignment. Match by field ID or column label. Responsive layouts can still hide columns. ESLint checks definitions it can resolve locally.

### Report review scope

Mark the report owner with `data-composition-type="report"`. Use Acorn PageContent for a complete report page and tag the region that owns measured results within a tab. ESLint checks that the marker appears on the declared owner. The review command emits `report` with `workspace-report` or `tab-report` for placement. For Cost and Usage, the URL fragment identifies the tab in Bugspray. Open the page and select that tab when collecting evidence.

The Report blueprint checks effective scope, labels and units, chart and table readability, data states, and recovery. Use Page with tabs for the outer layout. On Cost, check Recorded spending and the Breakdown results as reports. Apply settings checks to budget and cap editors. Changing the spending range updates historical figures while monthly figures and caps retain their calendar-month scope.

## Narrow waivers

Vue comment directives apply to one following line. Unused directives fail lint, so a package upgrade that recognizes these cases requires removing their waiver.

| Component | Reason and verification |
| --- | --- |
| `agents/create/P07CreateRecovery.vue` | “Abandon setup” irreversibly drops unfinished scope setup. P07 verifies the consequence warning and destructive confirmation. The shared rule's static verb list does not recognize Abandon. |
| `tools/ToolUploadPanel.vue` | “Replace module” overwrites stored source and can remove tools. Tools replacement tests verify the named confirmation and removed exports. The static verb list does not recognize Replace. |
| `knowledge-bases/KnowledgeBaseFiles.vue` | `TableRecordIdentity` renders a named native preview button. KP08 and table-guidance browser checks verify the contained button and row action; the rule cannot inspect a child component's template. |
| `model-access/ModelAccessOverview.vue` | The same identity component renders the named native Open button. Model Access and table-guidance checks verify the provider action; the rule cannot inspect its child template. |
| `cost/CostUserTable.vue`, `knowledge-bases/KnowledgeBaseList.vue` | DataTable requires a non-empty accessible column label. Its `actions: true` contract hides that label visually, verified by table-guidance checks. The source rule does not yet recognize that contract. |

The existing CSS waiver for section gaps of `calc(xl + lg)` remains: a shared section-gap token is needed. `reportNeedlessDisables` rejects a waiver once its line no longer violates the app's spacing rule. Destructive confirmation, keyboard behavior and rendered layout remain browser checks; source lint does not establish them.

`standalone-ui/require-collection-filter-set` requires Collections with filters to set `value.filterSet` and handle `collection-filter-change-request` when filters are enabled. Acorn Collection renders its FilterSet below search. The `filters` slot can hold contextual notices and recovery actions.
