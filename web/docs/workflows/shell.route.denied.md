# Show a restricted-page result

Behavior `shell.route.denied`, parent `SHELL-01`, planned browser test `e2e/shell.route.denied`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

A user without administrator permission requests a Cost or Usage page directly. The shell shows Access unavailable and no restricted product content while keeping permitted navigation usable.

- Preserve the requested URL so denial is explicit; hiding links alone is insufficient.
- The shell does not fetch protected data to decide whether to display the page.
- Production denial must follow authoritative permissions; the preview only demonstrates the visible result.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- role: member
- destination: Cost; Usage

Acceptance checks for the mapped browser definition:

1. Open Cost and Usage with member context; verify denied heading, no protected page body, and permitted navigation.
2. Verify administrator context can open both placeholders without being treated as a connected authorization pass.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
