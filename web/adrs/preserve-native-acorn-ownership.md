# Keep native Acorn controls responsible for interaction

## Context

The app supplies data, layout and workflow state. Acorn supplies component appearance, native interaction and layout for its own surfaces. Vue can project content into those surfaces while retaining the content and its handlers.

## Decision

- Use the shared neutral theme and native Acorn tables, tablists and controls. Local CSS owns host geometry, spacing and responsive composition. Let the native Table handle horizontal overflow, reserve column space before truncating identity, and preserve companion sizing when the catalog's geometry must remain visible.
- Place collection action hosts through the supplied Acorn API and keep the corresponding Vue menu and events in the original owner. When upgrading disconnected examples, upgrade descendants before the parent reads child APIs. Give the supported Acorn icon set precedence and keep the three existing Tabler paths that the pinned set lacks.
- Accept controlled selections synchronously when the native contract requires it. Reveal validation targets during dispatch, let Vue and native validation settle, and then restore a rejected value. The document preview handles Escape within the enclosing panel while nested native controls handle their own events. It returns Copy to idle after a clipboard denial. After a rejected tab change return focus to the accepted sibling to avoid activating the declined tab again.
- Preserve focus on the original action or the closest enabled replacement when an item moves or a collection rerenders. Include native controls inside open shadow roots. After navigation to Skills, wait for its enabled Create action and let the new workspace own focus. After split removal, check for a newer owner-selected target and leave a user's subsequent focus alone.
- When a collection-hosted table is projected into a focus-trapping review panel, wait for the collection to create its action controls before attaching the table. This keeps the table after those controls in visual and keyboard order.
- For a tablist styled with an underline marker, keep the selected tab background transparent and draw the underline from Acorn's native selection state when the component release paints the selected state as a pill.
- An Acorn table can supply a pointer row shortcut alongside a native keyboard action, and an actions column can keep an accessible label with its heading visually hidden. The app's Panel guidance keeps the unsaved-change status near Save and Clear. The Acorn lint follow-up tracks restoring enforcement for these patterns.

### Local workarounds for Acorn gaps

Each one relies on current Acorn behavior. Check it when the Acorn version changes and remove it when Acorn no longer needs it.

- Acorn Select keeps its native `<select>` visually hidden with `position: absolute` but gives it no positioned ancestor, so it is laid out against `<body>` and can make the document a second scroll owner. `.agent-form-fields` in `agents.css` and `.p05` in `P05StartingPrompts.vue` contain it with `position: relative`.
- ResourceAssignment has no public way to do what `P12AssignmentInternals.ts` does inside it. Those helpers rely on the element's own structure, browser tests check them, and they style nothing.
- The Vue binding of the reorderable list assigns `items` before `messages`, so the list would first announce "Items updated by the app…". `P06OrderRun.vue` sets `messages` on the element as soon as it exists.
- MainContent has no bottom inset, so the last line of a page can be clipped by a pixel or two at the end of the scroll. The phone-width delete test in `p17-delete-agent.spec.ts` accepts a 0.9 visible ratio for that reason.

## Consequences

The app can move and reproject controls without duplicating Acorn or browser interaction logic. Focus tests need to follow the actual native target, including targets projected through slots and located inside an open shadow tree.

[Acorn product-design rules](https://github.com/esconsulting-io/agentflow-ui-neutral/tree/main/context/product-design) · [Focus helper](../src/lib/tools-focus.ts) · Acorn lint follow-up: ES-993
