# Open a page within an area

Behavior `shell.navigation.page.open`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.page.open`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user selects a page from the current area's section navigation. The selected page opens at its own URL and its heading and active navigation match that page.

- The shell has 18 top-level pages: two in Agent Lab, ten in Agent Configuration, and six in Agent Context.
- The area navigation remains available while a placeholder or future product-area content is shown.
- Nested resource-detail routes, including knowledge-base tabs for a selected record, belong to their product workflows.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- page: all 18 top-level destinations
- layout: desktop; narrow menu

Acceptance checks for the mapped browser definition:

1. Exercise all 18 page links as an administrator; verify exact URL, heading, active link, and heading focus.
2. Exercise a page link in the narrow menu; verify closure and focus on the destination heading.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
