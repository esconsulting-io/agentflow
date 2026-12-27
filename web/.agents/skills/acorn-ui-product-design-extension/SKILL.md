---
name: acorn-ui-product-design-extension
description: App-specific additions to Acorn UI product design guidance, including the standalone app's shared Tabler SVG integration.
---

# Acorn UI Product Design Extension

Applies to user-facing UI in the AgentFlow standalone Vue app and its workflow previews. Shared Acorn guidance remains the source of component behavior, sizing and accessibility requirements.

## Native Acorn styling

Use the published Acorn Elements CSS and the neutral preset from [theme.css](../../../src/theme.css). The exact Acorn version is documented in the [README](../../../README.md#theme). Secondary text and table headers share the existing secondary foreground tokens. This app currently has no application theme overrides. Do not add app-owned component fonts, colors, backgrounds, borders, radii, hover/selected states, focus outlines, or control sizing. Use existing component variants and public size choices.

Apply Acorn's strict [approved-palette policy](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/visual-design.md#use-only-the-approved-palette) to application UI and workflow previews: use existing palette colors through shared semantic tokens. Do not invent a shade or local opacity/blend for a one-off visual adjustment. New palette colors must be rare, explicitly approved design-system additions; keep their justification and verification with the canonical shared palette.

Compose supplied headings and supporting copy with the published Acorn Heading and Text Vue bindings, also available through the app's [reexports](../../../src/components/AcornTypography.ts). Use Acorn Badge, Avatar, InformationList, Input/SearchInput, and Button instead of hand-styled substitutes.

Application CSS is limited to viewport geometry, region widths, scrolling, responsive visibility, content wrapping, accessibility positioning, and the arrangement of supplied content. Use the shared spacing scale for composition. Box and Stack keep their native inset and gap defaults; do not redefine their tokens in page CSS.

**Good:** A wide native collection uses Acorn Table's existing scroll behavior; a keyed record collection that should stay within a narrow pane opts into DataTable priority columns, keeps identity, decision-critical values and row actions primary, and lets Acorn center its empty state in the visible region. **Poor:** A fixed minimum table width clips fields and pulls the empty state off-center, or page CSS restyles cells and controls to compensate.

## Dialog dismissal

Put one accessible Close icon at the inline end of an ordinary Dialog or Drawer header. In AgentFlow, use the shared CreateDialog header close and CreateDrawer’s SurfaceHeader dismissal slot. Route Close and Escape through the same host policy. Confirm dismissal when it would discard meaningful changes and return focus to the opener. Confirmation dialogs use footer choices such as Keep editing and Discard changes. A footer Cancel that only dismisses the ordinary surface duplicates Close.

Acorn ConfirmationDialog presents the distinct outcomes of a decision, such as **Keep editing** and **Discard topic**.

`standalone-ui/dialog-close-uses-header-icon` checks ordinary dialogs and callers of the shared dialog shell. The app’s lint baseline tracks older exceptions so new dialog code follows the pattern. The Acorn lint package checks that a dialog’s action footer is directly inside its content section.

## Rename a saved item

Put **Rename** in the saved item's actions menu. The item detail must expose an accessible actions menu whenever the user can rename it. Review the detail in its editable mode even if its action menu is missing. Reuse the detail pattern appropriate to the item, such as a saved conversation or question-set editor.

Use the shared [CreateDialog](../../../src/components/CreateDialog.vue) with the header Close icon and the name action in its native footer. Open with the current name filled in and focused. Require a nonblank name. Closing or pressing Escape asks before discarding a changed name and restores focus to the menu trigger when the editor closes.

Use **Save** when the rename persists immediately. While the write is pending, guard dismissal and repeat submission. If the write fails, keep the dialog open and retain the edit for retry. Use **Apply name** when the rename belongs to a larger draft. Applying updates the draft, and the parent **Save** commits it.

The [Chat](../../../tests/browser/chat-live.spec.ts) and [Evaluations](../../../tests/browser/evaluations-live.spec.ts) browser tests verify the entry point, dismissal and their respective save flows.

## Drawer task actions

Put the action that completes or advances a drawer’s task in the owner’s native footer, outside its scrolling body. Use CreateDrawer’s submit API or supply buttons through `footer-actions`. Keep field actions, validation and explanatory copy with the work they affect. Use the dedicated floating save bar for an existing-record editor that owns an explicit save draft. A read-only or autosaving drawer can omit the footer. In a split drawer, keep the action in the pane whose fields it submits. Check that header Close and the primary action remain reachable after scrolling in a short viewport.

## Ordinary page titles

Follow Acorn's [ordinary-page title pattern](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/layout.md#use-a-consistent-title-on-ordinary-pages) for standalone collections, settings, reports, routed agent sections and placeholders. Collection supplies its own title; SettingsPage requires a title and keeps `size="xl"` independent of heading level. Preserve the title above loading, empty, unavailable and error content.

Chat, conversation panes, experiment comparison, tool/skill authoring and other full-width editors retain their activity-specific headers. Companion Panels, dialogs and drawers retain compact titles. Do not infer title eligibility from a route or MainContent variant alone.

Page-level tabs follow one stable title and any shared header content inside a single constrained MainContent. Usage and Cost use SettingsPage; its `controls` slot remains above Tabs, while `tab-controls` supplies compact filters at the inline end of the tabs row through Acorn's `data-acorn-tabs-controls` container. Keep filters outside the tablist and panels, preserve their accessible names, and omit a redundant visible range label. This row may also hold controls relevant only to the active tab; SettingsPage supplies `activeTab` to the slot and the host owns scope, visibility and retained values. Cost range changes recorded spending; monthly budgets and caps retain their current-month meaning. MainWorkArea owns scrolling for the whole page body. Tools uses PageContent with grouped tabs below the shared Tools title. The section-navigation shell supplies the SurfaceHeader. Record-detail tabs stay in their Panel.

Group the title and shared header content as the header. Keep the native `md` gap between that header and the tabs (16px on the default scale). Acorn applies `2xl` (48px) below the complete tabs/filter row by default and `md` (16px) when the active panel contains a collection. Acorn owns the horizontal filter alignment and compact spacing; the tablist scrolls within its available width on narrow pages. Keep native tab-list padding with its existing owner.

**Good:** Files shows its title above the coming-next state; the Skills access gate retains Skills; Chat keeps its existing header. **Poor:** Inject another title into every MainWorkArea, duplicate Collection's title, or remove page identity when access verification fails.

Verify the affected page titles at wide and narrow widths, including the relevant gated/error states and action wrapping. Check that the specialized workspaces retain their existing title treatment.

## Page descriptions and supporting copy

Use the active tenant and scope from the app shell for views that inherit it. Omit pills, descriptions and labels that repeat it. When a setting, action or result has a consequential difference in ownership, visibility or scope, explain that difference alongside the affected work.

Apply Acorn's shared [concise-copy rules](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/information-clarity.md#use-concise-specific-copy), [demo and preview identification](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/information-clarity.md#identify-independent-demo-and-preview-contexts), and [copy assessment and verification](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/information-clarity.md#what-to-assess). Use the shared [selection patterns](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/composition.md#reference-a-resource) when option differences need explanation.

Default to no page, collection or section description when the heading and visible content already explain the scope. Keep a page or collection description only for essential, non-obvious context that applies across it; keep a section description only when it adds context beyond the fields grouped under it. Do not inventory visible sections or paraphrase adjacent labels and controls. Keep descriptions static; place status, action instructions and field-specific guidance at the relevant state or control.

Make controls clear through their labels, affordances and feedback. Omit visible prose that explains clicking, tapping, hovering, scrolling, sorting or keyboard operation, including in captions and tooltips. Preserve accessible names and keyboard support. Keep metric definitions, input constraints, action consequences and recovery guidance for a specific blocked state.

Keep page headers, tab rows and toolbars free of descriptive lines beneath buttons and dropdowns. Make the control label and placement convey what it does. Put consequential context with the affected section or in the control's options. Keep necessary form guidance, validation and status with the work they support.

On a saved item's detail surface, group read-only facts in [ItemDetailInformation](../../../src/components/item-detail/ItemDetailInformation.vue) as visible label/value pairs. Keep values driven by an editable setting in the same group as its control and update them with the current selection. Use Acorn InlineAlert in the affected region when missing source data limits what the user sees. In Question Sets, the environment group lists Mocked tools and Live tools, and the Questions section warns about excluded source scenarios before the results.

Do not repeat the workspace already identified by the shell or explain internal inheritance machinery above a collection. Identify a consequential target at the action it affects. For example, Knowledge Bases starts with its heading, search and Create action; creation and pending-operation records retain their actual target labels. See the shared Information clarity guidance.

Skills and Knowledge Bases end at their tables. The application uses the same collection layout and copy with sample records in preview mode. Standalone workflow previews supply their own preview indicators.

**Good:** On Config, show the Identity and Model and behavior headings without “Identity, model, response settings, and agent relationships.”

**Poor:** Put “Name this agent and describe the work it does” under Identity while the Name and Description fields are visible, or list those groups in the Config page description.

Use field help only to say what to enter, clarify non-obvious use, or surface a consequential constraint. Explain where a value appears when that is useful and not already clear. Do not restate the field label or explain familiar controls.

**Good:** For Description, use “Summarize this agent’s role. It appears in the Agents list and is searchable.” Keep the Name helper “Shown when people choose this agent.”

**Poor:** Put “The language model this agent uses” under a Model field; it only repeats the label.

When option differences need explanation, put concise, verified distinctions with the options in a visible RadioGroup for a handful of choices, or a dedicated selection surface for a detailed choice. Do not compensate with generic helper copy under a Select or Combobox. Follow Acorn's shared [Information clarity](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/information-clarity.md) and [Composition](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/composition.md) guidance.

**Good:** Show a handful of meaningful choices together with concise, verified descriptions in a RadioGroup.

**Poor:** Hide choices whose differences matter in a Select and add one generic helper sentence that still does not explain the options.

## Refresh and recovery actions

Do not add persistent refresh or reload controls to collections, workspaces or settings. Load data on entry, update it after writes, and revalidate through the existing focus and host-change lifecycle.

Show a Refresh action only when it overrides an established background update cadence. Make the data being updated and pending state clear. A manual reload without a background cadence does not qualify.

Keep recovery actions contextual: Retry for failed reads, Check saved state or Check outcome for unconfirmed operations, and Reload current values for edit conflicts. Hide them once recovery succeeds. Name explicit operations for what they do, such as Generate preview, Discover models or Reindex.

## Collections in tabbed pages

Set `header: 'hidden'` on a Collection inside a PageContent tab panel. Keep its `title` value for collection messages and accessible control names. Leave the tabbed page header free of description text. Begin the panel with the collection's search, filters or results and keep action feedback near the content it affects. Use the native `md` gap (16px on the default scale) from the tabs row to the collection panel. Use the page's `title-actions` slot with `activeTab` for the primary creation or setup action and keep the button at Acorn's default `md` size. Keep selection-dependent actions with the table. Set a semantic heading level for data states based on the surrounding page.

In Evaluations, **New evaluation** and **New question set** use the same title row above the tabs and follow the active tab. Keep the title and tabs in place when changing to a tab without a primary action. The Results tab has its own report sections. The Tools page uses the same shared title and action placement for its catalog tabs.

## Collection header actions

Put a collection-wide Add, Create or Import in the collection header’s action area. Use Acorn Collection’s `primaryAction` and `renderAction` API when it owns the header, or the enclosing ContentSection’s `actions` slot when it supplies the collection heading. The action stays with that heading when an eligible collection is empty. A top-level tabbed catalog with a hidden collection header uses PageContent’s `title-actions` for the active tab. Keep row actions with their records, selection actions with the table, and parent form commits in their owning footer.

## Collections and search

Enable `AcornCollection`'s native search by default. Supply `search: { query, label, size? }` and handle `collection-query-request` and `collection-clear-request` in the app, which owns filtering the supplied rows. Use `size: 'md'` for the Skills and Artifacts Collections. Omit `search` only when search is not useful for that collection. Do not build a separate search field around a Collection. Distinguish a collection with no items from a query with no matching results.

## Filter scope and placement

Pass a filter configuration through `AcornCollection`'s `filterSet` value. Collection arranges it in `AcornFilterBar` and owns the Clear filters action. Use `AcornFilterBar` above the results when a collection has its own layout.

A filter in the page header normally applies to the full page. Put a report date dropdown at the trailing end of the title row on reports without tabs, using PageContent's `title-actions` slot. On tabbed reports, put it at the trailing end of the tabs row, outside the tablist and panels. Keep the controls in the same header region if they need to wrap at narrow widths. A tab-specific filter should appear only on the tab it affects. Preserve the actual scope of each filter and make mixed-period sections clear. Other section, chart, table or metric filters stay near the values they change. Keep interactive filters outside Disclosure summaries and trailing status slots.

**Good:** Cost uses one date picker on Overview, Breakdown, and Caching. Budget uses the calendar month and hides the picker. Returning to a reporting tab restores the selected period. **Poor:** A filter stays visible on a tab whose values it cannot change.

## Hero actions

Apply Acorn's shared [disabled-button tooltip rule](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/information-clarity.md#explain-disabled-buttons-in-tooltips) to unavailable buttons and dropdown triggers.

Collapse multiple page or collection hero actions into one task-named dropdown. For creation paths, use a primary **Create** button followed by a downward chevron, with each path named in the menu, such as **Create via chat** and **Upload tool**. The whole button opens the menu; do not use a split button or repeat the menu items as adjacent hero buttons. A single hero action stays direct.

Keep Collection or SurfaceHeader in charge of action placement. Use Acorn Menu and MenuItem through the composition’s supported action API; retain native styling, keyboard navigation, dismissal and focus return. Preserve each item’s permission checks and readable disabled reason. Closing a launched task returns focus to the menu trigger.

Verify pointer and keyboard selection, Escape, disabled paths, focus after returning from each task, and fit at narrow widths. This rule applies to page and collection hero actions; form commits and contextual recovery controls retain their own action placement.

## Primary button position

Place the primary button last in a horizontal peer group. It appears at the far right in left-to-right layouts and follows its peers in keyboard order. In a drawer with Validate and Upload, place Upload last.

## Dropdown action icons

Every dropdown menu action has a meaningful leading icon and a visible text label, including disabled and destructive actions. Apply this to hero menus, row-action menus and bulk-action menus throughout the standalone app. Use the same icon for the same action so menus remain easy to scan.

Supply decorative icons through AppIcon and the app’s purpose map. Let Acorn MenuItem own icon spacing, sizing and inherited foreground colors. Keep icons out of accessible names and keyboard focus; preserve action labels, disabled explanations and destructive treatment. The shared TableRowAction contract requires an icon for every item.

Verify that every action in the rendered menu has a visible decorative icon, that its accessible name still matches its label, and that keyboard navigation, selection and focus return work at wide and narrow widths.

## Report titles and spacing

Keep the page title in PageContent. Use a group title when it helps readers identify what the items share. Usage Overview starts with a row of labeled metrics, while Latency uses Request latency and Sub-agent latency to distinguish its two groups.

Use Acorn Stack's default `md` gap between peer report blocks. Put a visible top-level group title in the heading slot of a stacked Acorn ContentSection. Acorn Heading defaults to `md`, and ContentSection supplies the `sm` gap to the body. Use the native ReportCard heading slot for standalone chart titles. Nested chart content and report-specific title hierarchies follow their own roles.

`standalone-ui/report-titles-and-spacing` checks marked report stacks and the report bodies registered under Usage. Mark a new standard report stack with `data-composition-type="report"` to check its peer layout. Verify the rendered gaps when CSS or a child component controls the layout.

## ReportCard header controls

Put chart type and measure choices inside the ReportCard’s header actions menu, with the selected choice marked. Keep the Chart/Table switch visible when both views are available. Keep table-only filters with the drilldown table. Standalone ESLint recognizes static selector labels such as “Chart type” and “Trend measure”. When the menu label is generic or computed, declare its intent with `data-report-chart-control="type"` or `data-report-chart-control="measure"`.

Match the actions menu trigger height to the native Chart/Table switch when both appear in a ReportCard header. Use Acorn Button with `size="icon-sm"` for an icon-only trigger or `size="sm"` for a labeled trigger in the header’s actions slot.

For example, Daily spend uses `icon-sm` for its ellipsis. The default icon size makes that trigger taller than the switch.

## Tables

### Tables in report cards

Use ReportCard's default `md` body inset for drilldown tables so the leading edge aligns with the heading and the table stays inside the frame on both sides. Supply the table through the drilldown slot. ReportCard owns the outer inset, and Table or DataTable owns cell padding, column priorities, and scrolling.

For a card designed around an edge-to-edge table, use the card's explicit `body-inset="flush"` option. A standalone table can fill the frame supplied by its own ContentSection.

`standalone-ui/report-table-uses-card-inset` checks the card's inset declaration and inline padding or margin overrides on identifiable table wrappers in the same Vue file.

### Model chips in tables

Render `AcornModelChip` with `presentation="inline"` inside native table cells and DataTable `#cell` slots. The default model pill adds a background and padding that compete with the table's own row and cell treatment. Keep the standard pill presentation in forms, details, and other non-table contexts.

Apply these rules to every management table in the standalone app: agent and resource collections, Lab, Tools/Integrations/MCPs, Model Access and Cost. Use shared Table/DataTable behavior and native Acorn controls; keep data, column priorities, permissions and mutations in the application. Chart equivalents remain semantic, read-only data tables.

Follow Acorn's [management and acquisition rule](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/workflows.md#separate-managing-existing-records-from-adding-new-ones). On MCPs, show saved servers by default; **Add MCP** offers **From catalog** and **Custom**. The provider catalog opens only from that choice, in the same root MainWorkArea companion Panel as Custom. Keep the saved collection mounted beside it at wide widths and use Custom's companion-only layout at narrow widths; closing restores the collection and originating action. Do not mount or request the catalog on an ordinary management visit. **Good:** Search saved MCPs, then choose Add MCP → From catalog when adding a provider. **Poor:** Append the full provider catalog below the saved-server table.

Do not add routine Refresh or workspace-access refresh controls to healthy collection pages. Load on entry and context changes, keep data current after mutations, and recheck access automatically when the app regains focus. Show a specific retry or saved-state verification action only beside the failure or unconfirmed outcome that needs it; retrying a read must not repeat a successful write.

Use [TableRecordIdentity](../../../src/components/tables/TableRecordIdentity.vue) for supplied record identities and [TableRowActions](../../../src/components/tables/TableRowActions.vue) for ordinary row menus. These compose native Acorn primitives; they do not own permission checks or mutations. Mark numeric headers and cells with `data-acorn-table-numeric`. For generated DataTable action columns, set `actions: true` so the shared renderer hides the visible heading and reserves a narrow trailing column; retain the accessible Actions label. Native Table consumers use `data-acorn-table-actions` and a visually hidden heading. Keep inline state switches as labeled value controls.

- **Descriptions get their own column by default.** Keep the identity cell to the icon/avatar and record name so names and descriptions can be scanned independently. Put descriptions in a separately headed Description column; do not stack them beneath the name unless an explicitly reviewed compact layout calls for it. Hide a lower-priority description column in narrow containers when supported, and retain its full text in details or the identity tooltip.
  - **Good:** Server, Description, Status and Credentials are separate columns. **Poor:** Every server name has a second description line in the identity cell by default.
- **Record rows open details by default when a detail view exists.** Use Collection's native row activation and supply a unique `data-acorn-collection-row` ID for each actionable row; handle `collection-row-activate-request` in the app. Use the equivalent supported DataTable contract where applicable. Keep the record-name action available, preserve keyboard Enter/Space activation, and let the native owner exclude nested controls, modified clicks and text selection. Read-only inspection can still open details; summary rows with no destination stay noninteractive.
  - **Good:** Clicking a server description or focusing its row and pressing Enter opens that server. **Poor:** Only the name is clickable, or clicking a row menu also opens details.
- **Record names never wrap, and only truncated names get tooltips.** Reserve space for the icon and its gap. Shorten long names with an ellipsis, keep the complete accessible name, and reveal the full name on hover, keyboard focus and in record details. Measure actual text overflow and update after resizing or changing the name; do not show a tooltip or native title when the complete name already fits, even if the record has a description. Details also provide access on touch devices. Read-only identities without a detail view retain their full name through native table scrolling; avoid truncating a value with no accessible way to retrieve it.
  - **Good:** “International customer onboarding…” has a full-name tooltip; fully visible “Google Calendar” has none. **Poor:** Every record repeats its visible name and description in a tooltip, or two truncated names cannot be distinguished.
- Use a small inline icon beside the record name: the shared Table icon is 1rem (16px at the default root size), with the native small spacing gap (8px by default) and no background tile. A genuine record avatar uses Acorn Avatar at size 16. Keep the icon/avatar and name together on the same text line.
  - **Good:** A small book glyph sits just before “Product documentation.” **Poor:** A 36px tile takes width from the name or floats separately from its first line.
- **Keep the full column heading and each numeric value on one line.** Keep sort indicators beside the heading, and keep signs, separators, currency codes, percentages and other units with the number. For a DataTable cell slot, put `data-acorn-table-numeric` on the element that renders the complete formatted value. Give columns enough room for the full heading and numeric value, then use the table's own horizontal scroller if the remaining columns cannot fit. Keep status badges, dates and action labels on one line. Descriptive text may wrap between words when the column deliberately supports multiline content.
  - **Good:** “Refresh required” remains a complete, single-line badge. **Poor:** `overflow-wrap:anywhere`, `word-break:break-all` or hyphenation breaks a label into syllables.
- Give identity the flexible space; size metadata to its supported content and keep the action column narrow. Set column budgets from realistic values, including the longest status and formatted date, rather than equal shares or the shortest demo row.
  - **Good:** Names have room while Files, Updated and Status fit their labels and values. **Poor:** Group has spare width while the name is squeezed beside its icon.
- **Row actions use one icon-only ellipsis menu button.** Keep it visible and aligned in the trailing column, with no visible Actions header. Give it a resource-specific accessible name such as “Actions for Product documentation.” Use Acorn Menu/MenuItem for opening, navigation, activation, dismissal and focus return; opening it must not select the record.
  - **Good:** One ellipsis opens Refresh and Delete for the named row using pointer or keyboard. **Poor:** Every row repeats text buttons, required actions appear only on hover, or menu activation also opens record details.
- Explain unavailable actions in readable menu text and associate each reason with its item. Keep the menu available when its items are unavailable. Distinguish unsupported actions, missing permission, work in progress and an outcome that needs confirmation using the evidence the host actually has.
  - **Good:** A disabled Refresh says “Refresh is in progress”; an uncertain result asks the user to check its status. **Poor:** Pale controls or a hover-only title leave the reason unexplained.
- Separate destructive actions from routine actions, use their native destructive treatment, and confirm deletion. Close the confirmation through its supported open state before removing its content so it can release isolation and restore focus. Cancellation returns to the row menu; successful removal returns to a connected table or nearby control.
  - **Good:** Delete sits below a separator; Cancel restores the ellipsis button without a write. **Poor:** Delete is as prominent as Refresh, cancellation loses focus, or a deleted row remains the focus destination.
- Keep comparable rows at the same native density and vertically align their content. Left-align text, right-align numeric values and match each header to its column. Only deliberately multiline content should increase row height; do not impose a fixed height that clips enlarged text.
  - **Good:** Names, badges and menus line up across rows. **Poor:** Wrapped buttons and badges create irregular rows, or application CSS changes cell padding to hide the problem.
- When a description wraps, align the complete inline identity (icon/avatar plus name) with the description's first line. Keep the other columns vertically centered. Single-line rows retain centered alignment. Mark the supplied description block with `data-acorn-table-description`; Table measures its rendered lines and owns the alignment, including after resizing or hiding the column. Keep the full description available in details when the cell clamps it to two lines; an identity tooltip may include it only when the name itself is truncated. Without a detail view, show the complete supplied description or excerpt with normal word wrapping.
  - **Good:** A two-line description starts beside the name and its small inline icon, while status, count, date and ellipsis stay centered in the taller row. **Poor:** The icon and name sit on different lines, every cell becomes top-aligned, or shortening the description leaves the identity stuck at the top.
- Make sortable columns discoverable and keep their indicators in a stable space. Preserve visible active direction and native `aria-sort`; clear the state when sorting is removed. Sort by the displayed value when presentation normalizes multiple raw values to one label.
  - **Good:** An unsorted header has a sort affordance; its arrow updates without shifting the label. Knowledge Bases displays completed/complete/ready/blank as Ready and sorts those labels together. **Poor:** Headers look passive, direction is invisible, or identical Ready badges sort as different statuses.
- Respond to the actual table container. Hide lower-priority columns first, keep identity, decision-critical status, the active sort column and row actions reachable, and expose hidden metadata in details. If the remaining columns cannot fit, use Table's native scroller. Preserve their minimum widths and keep horizontal scrolling inside the table.
  - **Good:** A narrow table drops Description before essential fields and scrolls when needed; details retain Updated and other hidden values. **Poor:** A fixed-layout fallback clears minimum widths, compresses words, clips actions or enlarges the whole document's scroll area.

Verify separate description columns and native row activation with pointer, Enter and Space. Check that full names have no tooltip and truncated names reveal their full text on hover and focus, including after resizing. Check long and unbroken names, the longest status, missing values, populated/loading/empty/no-results/error states, and error recovery. Exercise narrow containers, enlarged text, RTL, keyboard sorting, menu navigation, disabled explanations, confirmation cancellation and focus after deletion. The [cross-app table checks](../../../tests/browser/table-guidance.spec.ts), Knowledge Bases [table checks](../../../tests/browser/knowledge-bases-table.spec.ts) and [row-operation checks](../../../tests/browser/knowledge-bases-kp07.spec.ts) cover the shared rules and consumers; local fixtures do not establish connected backend authorization.

### Multiple values in one DataTable cell

Show up to two values in the column's meaningful order. Show the table's empty-value treatment for zero values. When the list has hidden values, label the overflow action **+N more**, where N is the total minus the number visible. For example, **Refund policy consistency** shows Run 1 and Run 2 with **+1 more**.

Use stacked Acorn Text for names and configuration labels. Use passive Acorn Badge chips when boundaries help distinguish short choices. Experiments uses `AcornBadge variant="choice"` for its candidate configurations. Give distinguishing suffixes room to wrap. Check the longest realistic labels at desktop and phone widths and with enlarged text. If two typical labels exceed the row's height budget, show one value and adjust the count. When space supports only a count, use a named action such as **View 8 candidates**.

Give the overflow action an accessible name that contains the visible count, column subject, and row identity, such as **+1 more candidates for Refund policy consistency**. Activate it independently of row navigation by pointer, touch, Enter, or Space. Reveal the full ordered list, including values visible in the cell. Use a dialog with a scrollable body for long lists, keep its close control reachable, and return focus to the opener.

Review the cap, count, label readability, complete list, and focus in the rendered table. [Compare the same fixtures as text and chips](https://github.com/esconsulting-io/agentflow-standalone-app/blob/d9a7e22d48efa9f48782b6778c3bdda0ae00f96f/prototypes/experiments-candidates/index.html). Serve the preview from the root of a checkout of that repository with `pnpm exec vite --config prototypes/experiments-candidates/vite.config.ts`.

## Loading, empty and error states

Place the result state at the scope of the missing data. When every section needs the same data, show one Acorn EmptyState with its panel variant in the report body and keep the report's title, navigation, and available filters visible. When the report has usable data, keep each card's heading and use the plain EmptyState in the affected card body. Use Acorn ViewResult for unavailability in the relevant card, and hide controls that require the missing data. Let the report determine the state and supply its copy and any recovery action.

Acorn EmptyState supplies a decorative Tabler archive icon by default in Standalone. Supply a graphic only when it conveys something specific to the empty state. A loading indicator owns the graphic while the result is loading.

Use the shared ReportEmptyState for report bodies and cards. It uses the Analytics concept icon by default. Reports can provide a named concept such as Feedback when it describes the missing data more precisely.

In Analytics Feedback, a successful read with a confirmed zero aggregate and no topic or unclassified ratings shows one empty report. If the aggregate is missing and the breakdown contains no ratings, show one unavailable report. Any rating count above zero keeps the report cards available, including when the other card's data is missing. A measured 0% positive rate remains a metric. Keep the shared date picker and suggest widening the range only if a wider choice exists.

Use the Tools collection's loading treatment for table-backed collections. Keep the collection title, controls and table headers in place while the shared `CollectionLoadingState` shows a centered spinner and a collection-specific label in the table body. Disable sorting until the rows are ready. With Acorn DataTable, set `result.status` to `loading` and render the shared state in the `state` slot.

Every user-facing data-backed page or component must have an approved treatment for each applicable loading, empty and error state. A collection must distinguish no assigned items from no query or filter matches. Show loading as loading, never as an empty result; show request failures as errors, never as empty results. Provide a specific recovery action for errors when a safe recovery path exists.

Use an Acorn spinner, skeleton, or progress indicator for visible loading feedback. For reports, Acorn ViewResult provides the initial loading state. When a range or filter changes and the report keeps its previous results, use the shared `LoadingStatus` spinner and label the scope those results still represent. Background refreshes can stay quiet while usable results match the selected scope.

A state is approved when its behavior and content are defined in an approved workflow brief or design, or in a documented shared pattern. Using an Acorn primitive such as `AcornSkeleton`, `AcornLoadingIndicator` or `AcornEmptyState` does not by itself approve the state-specific copy, action or recovery behavior.

During design review, trace each page and data-backed component through its applicable states and flag any state that is missing or has no approved treatment. Review loading, empty/no-results, error and recovery states as applicable, not only the populated view. Pass a state only when its approved treatment is evident. If the artifact does not show enough evidence to verify it, report an Unverified finding that names the missing state or evidence. Mark a state Not applicable only when the code or data contract shows that it cannot occur.

## Forms and labels

When a task names an existing form as a visual reference, open it in the specified environment and state. Compare the rendered grouping, dividers, alignment and field widths at comparable viewport sizes, including narrow reflow.

Use the shared settings field layout in [settings-forms.css](../../../src/components/settings/settings-forms.css) for forms that follow Agent settings or Chat configuration. SettingsSection cards supply it automatically. Outside a card, use `settings-field-layout` on the form or settings region. Use AcornForm's horizontal layout for ordinary settings rows. At desktop width, the label stays at the start of the row and the control aligns to the end of the card. At narrow widths, the label and control stack. Choose control widths through AcornFormField, and use the shared `settings-page-column` when a page needs the centered Chat configuration width. Give managed lists their own visible group label unless the section heading already names the collection.

Use AcornFormField for every labeled settings input, including a ModelPicker that combines model and reasoning in one menu. Inherit the enclosing Form's appearance and control size. Compare label typography and the closed trigger's typography, height, border, radius, and shadow with a neighboring input of the same size. Pickers can use different widths and popup interactions to fit their content. Keep the chosen model and reasoning available through the trigger's accessible name.

Use the standard FormField width for a combined model and reasoning picker. Check the closed trigger after choosing an explicit model with a reasoning value. Give both values room to wrap and keep the chevron clear at narrow widths.

Give empty editable text, number, and multiline inputs a useful placeholder and a persistent associated label. Explain what a blank value means when leaving the field empty has a defined effect. Otherwise, use a short example or format hint for a single-line field and a short prompt for multiline input. Keep the placeholder separate from the submitted value, and verify that it fits at phone width and returns when the field is cleared. Use the component's empty prompt for pickers.

### Model and reasoning pickers

When a model picker edits a setting that supports configurable reasoning, use one Acorn ModelPicker trigger. Its menu contains model selection and the effort choices supported by the selected model. Show the current model and effort on the trigger and in its accessible name. If the model cannot configure reasoning, omit the effort action and clear any incompatible draft effort when switching models. Controls that only select an embedding model or cannot save an effort use model selection alone.

### Switches with dependent settings

Use an Acorn Switch with a persistent label that names the setting. When the switch is off, keep the dependent controls unavailable and apply the off behavior regardless of any previously entered values. When on, make the controls available and use the setting's normal validation and save behavior. If the user reverses the switch within the same draft, restore any values they entered or edited.

For a single dependent value, reveal its field inline below the switch. Limit run cost hides Maximum cost and applies no per-run cap while off. Turning it on reveals the amount and requires a valid value. A saved cap opens with the switch on and its amount visible. An inherited limit follows its own inheritance behavior.

For a setting with a separate editor, use Acorn ConfigurationForm's configuration action. Require JSON responses keeps Edit response format visible and disabled while off. Turning the switch on enables the action and lets users open the editor. The editor applies to the Agent configuration draft, and Save config commits that draft.

Map both editable switch states for review. Check keyboard access, what the switch shows or enables, what the off state submits, and restoration of values before save.

### Settings card spacing

Treat a heading and its framed settings card as one group. Keep the vertical gap from the previous card's bottom border to the next heading at least twice the gap from that heading to its own card's top border. Apply the same minimum between an in-content page title and the first section heading. Measure the rendered gaps at desktop and phone widths.

Use SettingsSection for the heading and card and `settings-card-stack` for the space between groups. Chat configuration is the reference. The default scale gives 16 px from a section heading to its own card and 48 px between sections.

### Item management

Use Acorn Item Management for short lists of child items with inline editors. Display each item as a labeled summary row, including when there is only one item or editing is unavailable. Edit expands that row around its fields. Put the list's Add action below the rows when the region declares that placement. Keep Add available in the empty state.

Use a horizontal label and input for compact settings where space permits, and let the row wrap in reading order at narrow widths. Give related settings one input when Acorn already supplies the combination. Evaluation candidates summarize the model and reasoning in display and use the compact ModelPicker with its reasoning choices when editing. Apply updates the evaluation draft. Cancel restores the prior row or removes the unconfirmed new row. Run evaluation requires at least one candidate.

### Section and field layout on Config

Use one native form on Config. Place section headings above the plain bodies of their ContentSections. Use `AcornForm layout="horizontal"` with standard control appearance and `AcornConfigurationForm layout="sectioned"` for generated fields. Labels and help are beside compact controls when the row is wide enough. Stack labels above multiline controls using a field layout override, including read-only textareas. Heading placement belongs to ContentSection and is independent of field layout. SettingsSection defaults to stacked headings. Set `layout="split"` explicitly for a side-by-side section. Its form variant controls whether the body is plain.

Reserve InformationList and ConfigurationForm's `details` layout for supporting label/value facts on object detail surfaces. Do not use them to lay out a Config page or its settings sections, including read-only relationship fields. Keep permissions, draft state, validation and save behavior in the host.

**Good:** Identity stacks Description at full width. Model and behavior puts the label and help beside each compact select. **Poor:** Config uses an information list with labels and help in one column and values or quiet controls beside them.

### Settings section composition

Omit persistent badges or copy that only announce autosave. Show pending saves, uncertainty, failures and recovery near the affected work. Let a clear on-screen result confirm a successful save.


A settings section shows its content directly. Use `SettingsSection` with its default framed card or `variant="form"` for a plain body. Put independent settings groups in separate visible sections, with clear headings and the page's existing section spacing. Use tabs when the groups need separate navigation. Keep primary and routine settings visible so people can scan and compare them. For optional technical details, use Acorn's plain Disclosure without `variant="section"`; give it a specific label and keep essential actions, errors and recovery visible.

Put section-wide settings actions in a dedicated action group. Leave at least `--acorn-space-sm` between the group and the nearest input on desktop and mobile. Integrated controls such as picker toggles and input suffixes use their component's own spacing. Record `settingsActions: 'standalone'` on the owning app-map region or edit mode so Bugspray can select the spacing probe.

Use Disclosure for content whose expansion is part of a distinct task, such as optional fields in a creation form, an expandable record, or technical output. Avoid the framed section treatment for optional settings details.

When editing a value or settings group, replace its read-only display with the input or edit flow in that location. Retain the field's context and label, then return to the updated display after a confirmed save or to the previous display after cancellation.

A visible switch is directly operable as soon as the user has permission and the setting is ready. For settings with an explicit save, activating the switch starts or updates the local draft. Show the associated settings action beside the switch as a secondary icon-only button. Disable the action while the switch is off and put its fields in the dialog.

After a confirmed save, let the updated value communicate the result. Omit visible success text or toasts that repeat the saved value. A concise screen-reader-only status can confirm completion. Keep validation errors, failed saves, conflicts and unconfirmed outcomes visible with their relevant recovery actions.

**Good:** Monthly cap switches from its displayed amount to the labeled cap input, then returns to the saved amount with Edit cap. **Poor:** The old amount remains above the input, or saving adds “Cap saved. Monthly cap: $45.00” beneath an already updated $45.00 figure.

Use `AcornConfigurationForm` for typed settings groups that need consistent display and edit states, including grouped and wide layouts. If a needed behavior is reusable and fits ConfigurationForm's field-group responsibility, extend that shared component and consume it here in the same increment. Do not add a local field renderer just to avoid extending the shared component. Keep AgentFlow's data, permissions, draft acceptance, validation policy and save actions in the host. Use `AcornInformationList` for supporting static label/value facts on object detail surfaces; use stacked read-only fields for those values on Config pages.

**Good:** Agent settings share one field definition across display and edit modes; Acorn renders it and AgentFlow accepts the draft after a successful save. **Poor:** `AgentConfigField.vue` duplicates labels, controls and display values because ConfigurationForm needs a reusable text or select field.

Wrap composed user-facing forms in `AcornForm`. Give it an explicit `layout` and `control-size`, then supply exactly one direct native `<form>` without nesting another form inside it. Keep submit handling, IDs, names, values, constraints and native control state on that supplied form and its controls. Let Acorn controls inherit the shared size; keep a local size only for a deliberate exception.

Opt editable settings forms into the shared Acorn width policy with `data-acorn-settings-widths` on the native form. Use the small width for numeric and date/time inputs, the capped standard width for single-line text and single-value selects or pickers, and native sizing for switches and other choice buttons. Textareas and rich-text editors take the full field width with their labels above. Use named Acorn width overrides for settings with a distinct sizing need. Horizontal rows use side-by-side labels and controls when the field container is at least 30rem (480px at the default font size). Below 30rem, labels and controls stack. Verify matching widths across values and check narrow reflow with rendered browser measurements.

Use the field name alone as its label. Show an applicable default as the selected value. When a field needs an explicit value, enforce the requirement through native or component validation and explain how to fix an empty field when validation appears. Keep “required” and asterisks out of input labels.

Every data-entry control needs a visible, programmatically associated label. Use `AcornFormField` for one native input, textarea or select, including `AcornSelect` around its native select; it owns the label/help/error association and field arrangement. Use a `<fieldset>` and `<legend>` for related radio or checkbox choices, with a label for each choice. Placeholders and helper text do not replace labels. `AcornForm` sets shared presentation defaults but does not create labels. For other multi-control composites, follow their documented native label pattern; do not use app CSS to fix label typography.

**Good:** An AcornSelect inside AcornFormField receives the field's visible native label and inherits the form's control size. **Poor:** A Select uses only a placeholder, a separate unassociated label, or an explicit control size that silently bypasses the form default.

## Collection detail panels and unsaved changes

Put Delete or Remove for a saved record or credential in the detail header's More actions menu. Use a leading icon, native destructive treatment and the existing confirmation flow. Name the record and consequences in confirmation, including any unsaved edits it discards. Keep collection and detail actions on the same permission and mutation path. Keep controls that remove individual fields, choices or rows beside the values they affect.

Use the shared save bar when one draft belongs to the whole page or drawer. Place it below the scrollable body of a full-page form. In a drawer, float it above the body and leave room for the last field and focused controls to scroll into view. Keep inline actions beside the content they save. Creation, upload, autosave and read-only surfaces use their own action rules.

Show “There are unsaved changes” at the inline start and Clear and Save at the inline end when values differ from the last confirmed saved state. Clear restores saved values, removes replacement secrets and validation, and keeps the editor open. Manual reversion, Clear and confirmed Save hide the bar. Retain it during saves, failed saves and saved-state recovery. Block Clear and overlapping mutations while an operation is pending or its outcome is unknown.

Use shared Acorn text and buttons for the bar. Before a focused bar disappears, recover focus inside the editor without taking outside focus. Preserve native confirmation motion, keyboard behavior and focus return. Verify clean, edited, manually reverted, cleared, saving, failed and partially saved states, including long content, narrow layouts, right-to-left layout and reduced motion.

## Main-content body presets

Follow shared Acorn product-design's **MainContent body presets** for page geometry. There are exactly two supported choices: `constrained` (default) for Agents, Skills and other ordinary pages; `full-width` for canvases and editors that use the available area. Do not combine independent width/padding settings or introduce another preset. The shared layout reference owns the measurements and scroll/split rules; this app's [reviewed proposal and HTML preview](https://github.com/esconsulting-io/agentflow-standalone-app/blob/d9a7e22d48efa9f48782b6778c3bdda0ae00f96f/prototypes/default-main-content/PLAN.md) records the concrete consumers.

Use `AcornMainContent` from the shared Acorn Vue package. Agents list/detail and the Skills page body consume its constrained preset. Tools uses the constrained inset supplied by PageContent. Keep the native component and generated binding in Acorn; do not recreate them with application theme or component overrides. Consume released Acorn packages using the exact versions in `package.json` and the checked-in lockfile; verify release availability before changing a published dependency pin.

Place the body preset inside MainWorkArea's `main-content` region, with headers and navigation outside it. Keep one page-inset owner and one scroll owner per body. A full-width editor can compose a local canvas/settings split and a native Box inside its settings Panel; application-level selected-record details still open at the root MainWorkArea as described below.

**Good:** Agents and Skills use the same constrained geometry; a workflow uses full width with native local regions. **Poor:** A page changes its padding/max-width separately, constrains the entire MainWorkArea, or moves a tool-detail split under its tabbed header.

## Shell and surface headers

AppLayout normally has two primary children: Acorn Navigation and Acorn MainWorkArea. Use MainWorkArea's `shell-navigation` variant for collections and `resource-detail-with-navigation` for agent details. Supply complete SurfaceHeaders through `surface-header` and `navigation-header`, with scrolling navigation in `section-navigation` and the page body in `main-content`.

The section-navigation region inside MainWorkArea starts with an Acorn SurfaceHeader above its scrolling Acorn Navigation; keep the header visible when its links scroll.

Use released AcornMainContent for Agents list/detail and Skills, and Acorn PageContent for Tools. Keep the shell headers outside the inset. MainWorkArea owns the page scroll, and wide tables keep horizontal scrolling in their own regions. Use MainContent's `full-width` variant for canvases and editors.

Application navigation uses Acorn's native header, footer, utilities and toggle. It starts collapsed and expands to the native 254px width. AppLayout owns its application separator; MainWorkArea keeps section navigation borderless in the app and previews.

SurfaceHeader owns row geometry, inset, and separators. Use Acorn Heading in its heading slot and retain native Tabs styling. Page-level tabs follow the title and shared controls inside MainContent. The section-navigation shell retains its workspace SurfaceHeader. Keep page descriptions in the body. Do not restore the former SNC-SPA header skin, host-height patches, or page-specific tab styling.

**Breadcrumbs:** For a record detail and its section-navigation views, use `AcornBreadcrumb variant="path"` in SurfaceHeader's breadcrumbs slot. Keep the trail at the record level, such as Agents › Appointment Scheduler. Link each parent record to its actual route and mark the current record crumb. Do not append the active detail section (Config, Skills, and so on); section navigation already identifies it. For nested record details, include the parent-record hierarchy through the current record. Do not substitute a lone “Back to …” button. Keep the trail visible at narrow widths and preserve the page's accessible heading and focus behavior.

AppLayout owns the vertical separator beside application navigation. MainWorkArea uses the navigation background to separate section navigation from main content, without a vertical border beside its body or header. Keep these native Acorn treatments; do not add navigation borders in app CSS. The application separator uses the shared separator color, follows RTL, and disappears with hidden navigation.

Verify the actual separator positions for adjacent title, action, tabs, and Panel headers. The application-level split belongs at the root MainWorkArea directly supplied to AppLayout; the complete page stays in its primary pane and the companion Panel begins at the top of the work area.

## Reuse layout behavior

Use a shared layout component's supported modes for pane visibility, sizing and expanded views. `AcornSplitLayout` supplies `primary` for the catalog, `split` for catalog plus detail, and `companion` for an expanded detail workspace. Keep the complete catalog in its primary slot and the selected workspace in its companion slot. Let the component retain mounted content, suppress inactive panes, manage their accessibility state and provide its native expanded-pane treatment. The app owns route state, selection and the appropriate heading/return-focus target.

**Anti-pattern:** hiding the entire SplitLayout in page code and rendering an expanded detail workspace as its sibling, or adding a page-owned overlay/visibility mechanism for a mode the shared layout already supports. This duplicates pane lifecycle and accessibility behavior and makes layout consumers inconsistent.

**Good:** experiment detail switches the existing SplitLayout to `view="companion"`; Close returns it to `view="primary"` with the catalog retained. Explorer uses `view="split"` for its catalog and transcript. New layout behavior belongs in a shared primitive when its public API cannot express the requirement; review that contract before introducing a page-specific substitute.

## Icons

Use Acorn's shared Tabler Outline SVGs through [AppIcon.vue](../../../src/components/AppIcon.vue), including navigation, page placeholders and workflow previews. The component delegates to Acorn's TablerIcon Vue renderer, which produces a decorative native SVG without a font dependency. Acorn owns the default artwork. The app maps named concepts to Tabler icons in [icon-map.json](../../../src/lib/icon-map.json). Reuse the same concept when it appears across surfaces, such as `concept.feedback` in Analytics empty states. Follow the [icon setup](../../../README.md#icons) and preserve the [third-party license notice](../../../public/THIRD_PARTY_NOTICES.txt).

In Button content, put `data-acorn-button-icon="start"` or `"end"` on the direct `AppIcon` child, including icon-only actions. Vue forwards the marker to its native SVG, which follows Acorn's supplied-icon composition. Name icon-only native buttons with `aria-label`; let Acorn infer their square sizing at the selected control height.

**Good:** `<button type="button" aria-label="Configure run"><AppIcon name="area.configuration" data-acorn-button-icon="start" /></button>` inside AcornButton. **Poor:** Omitting the marker because AppIcon is already decorative, then adding application CSS to remove the ordinary button padding.

**Good:** The sign-in button supplies `<AppIcon name="action.continue" data-acorn-button-icon="end" />` beside its visible label. The app map selects `arrow-right`. The shell preview uses the same component with typed page roles such as `page.agents`.

**Poor:** A view imports another icon library or repeats an SVG path for an icon already covered by an app role. That creates multiple places to change when the app changes its icon selection.

Shared reference: Acorn's [icon maps and assets](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/apps/docs/src/content/docs/components/icons.mdx) describes supplied icon content and optional scoped overrides. This app uses the shared Tabler SVG renderer.

Verify the real app with the local browser configuration and render the standalone previews: navigation and page icons, the arrow, lock and success check must render as SVGs from the shared Acorn setup, remain decorative, and preserve native control names, focus and layout. These local checks do not establish connected Auth0 verification.

## Tab content spacing

Leave at least `--acorn-space-md` between an underlined tab list and the first text or frame. Use the layout gap or a content wrapper. Acorn resets panel padding. Measure every active tab at desktop and phone widths, including code and file viewers.
