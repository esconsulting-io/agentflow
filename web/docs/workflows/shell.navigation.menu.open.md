# Open navigation on a narrow screen

Behavior `shell.navigation.menu.open`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.menu.open`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user selects Open navigation while the desktop sidebars are hidden. A named modal navigation menu opens with product areas and the current area's available pages.

- Use the shipped Acorn Drawer for modality, focus isolation, and body scrolling.
- Opening places focus within the menu; all page destinations remain reachable in short/narrow hosts.
- The page behind the menu does not remain keyboard-interactive.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- current area: all three
- host: narrow; short narrow

Acceptance checks for the mapped browser definition:

1. Open the menu at narrow widths and verify its accessible name, available destinations, focus entry, and reachable final link.
2. Tab through the menu and verify focus stays within the modal.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
