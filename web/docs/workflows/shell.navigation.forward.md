# Navigate Forward

Behavior `shell.navigation.forward`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.forward`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user invokes browser Forward after returning to an earlier shell page. The later page, URL, heading, and active navigation are restored.

- Forward remains available after Back; handling popstate does not push another history entry.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- history transition: within an area; across areas

Acceptance checks for the mapped browser definition:

1. Use Back then Forward within an area and across areas; verify the later page and selections.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
