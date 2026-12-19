# Open a direct page link

Behavior `shell.route.open`, parent `SHELL-01`, planned browser test `e2e/shell.route.open`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The application initializes at a supported page URL. The shell opens the requested page with matching area/page navigation, retaining its query and fragment.

- Initialization includes direct visits, new tabs, and reloads; no default-page redirect may replace a supported page URL.
- Only the preview root defaults to /lab/experiments. The production root and safe post-login return routing remain shared auth integration work.
- Production auth-return support must register approved shell routes without weakening same-origin/auth/API destination validation.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- route: all 18 supported destinations
- initialization: direct visit; reload; new tab
- URL state: pathname only; query and fragment

Acceptance checks for the mapped browser definition:

1. Open each supported route directly and check its heading and selections.
2. Reload a supported route containing query/fragment and verify retention.
3. Confirm signed-out access remains governed by the shared auth contract when implemented.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.
