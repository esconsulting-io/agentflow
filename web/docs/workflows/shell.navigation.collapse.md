# Compact the application navigation

Behavior `shell.navigation.collapse`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.collapse`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user selects Collapse navigation in the desktop shell. The primary navigation becomes an icon rail while retaining accessible destination names and the current selection.

- Section navigation and active page remain available; compacting does not change the URL or context.
- Use the shipped Acorn Navigation collapsed contract, including its accessible labels and keyboard hints.
- The compact preference is in-memory in preview v1; persistence is not part of this behavior.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- current area: all three
- input: pointer; keyboard

Acceptance checks for the mapped browser definition:

1. Collapse navigation in each area; check the current URL and usable named primary links.
2. Keyboard-focus the compact destinations and inspect their visible hints.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
