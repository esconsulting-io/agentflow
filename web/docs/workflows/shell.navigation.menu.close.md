# Dismiss the narrow navigation menu

Behavior `shell.navigation.menu.close`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.menu.close`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user dismisses the open narrow-screen menu without selecting a destination. The menu closes, the page and URL remain unchanged, and focus returns to Open navigation.

- Close button and Escape are equivalent dismissal paths.
- Selecting a destination closes through the page/area navigation behavior and focuses that page's heading.
- Returning to a desktop layout also closes the narrow menu so it cannot obscure the desktop shell.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- dismissal: close button; Escape; return to desktop layout

Acceptance checks for the mapped browser definition:

1. Dismiss with Close and Escape and verify focus recovery plus unchanged route.
2. Resize an open menu to desktop; verify it closes and desktop navigation remains usable.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
