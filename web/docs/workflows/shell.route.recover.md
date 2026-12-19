# Return from an unknown page

Behavior `shell.route.recover`, parent `SHELL-01`, planned browser test `e2e/shell.route.recover`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user selects Go to Agent Lab from the missing-page result. The default Agent Lab page opens and its URL, heading, active navigation, and focus agree.

- Recovery uses a normal same-origin link and does not replay failed requests.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- input: pointer; keyboard

Acceptance checks for the mapped browser definition:

1. Activate the recovery link by click and Enter; verify /lab/experiments and heading focus.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
