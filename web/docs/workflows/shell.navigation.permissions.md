# Show permitted navigation

Behavior `shell.navigation.permissions`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.permissions`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The shell receives the user's resolved role and permissions. The available page links match that role; Cost and Usage are visible only for administrators.

- Cost and Usage are admin-only in the inspected source; other in-scope links are shown for both preview roles.
- Preview role selection is a simulation outside the app canvas; it is not an authentication or authorization mechanism.
- Production visibility must use authoritative session permissions, with the backend still enforcing data access.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- role: administrator; member
- location: desktop navigation; narrow menu

Acceptance checks for the mapped browser definition:

1. For each role, check the available links in desktop and narrow navigation.
2. Verify no hidden administrator destination remains keyboard reachable for a member.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
