# Show an unknown-page result

Behavior `shell.route.unknown`, parent `SHELL-01`, planned browser test `e2e/shell.route.unknown`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The application receives an unsupported page URL. The shell shows Page not found while keeping product-area navigation and a return to Agent Lab available.

- Unknown paths are not silently converted into a successful product page.
- Production auth callback/API routes stay owned by their existing handlers; they are not product-area routes.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- unknown destination: unknown area; unknown page within a known area

Acceptance checks for the mapped browser definition:

1. Open an unknown area path and an unknown page path; verify the missing-page heading, recovery link, and available primary navigation.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
