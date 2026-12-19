# Open a product area

Behavior `shell.navigation.area.open`, parent `SHELL-01`, planned browser test `e2e/shell.navigation.area.open`.

All rows use the shared [preview v1](http://127.0.0.1:5187/). The [inventory](../behaviors.json) is canonical: definition `reviewed` after source and scope review in this task; preview `ready_for_review`; approval `pending`; implementation Goal, connected E2E, and human QA `not_started`. This records agent review of the proposed definition, not user approval.

## Behavior and conditions

The user selects a different product area from the primary navigation. The selected area's default page opens with the matching primary selection, section navigation, heading, and URL.

- Agent Lab → /lab/experiments; Agent Configuration → /configuration/agent; Agent Context → /context/files.
- Re-selecting the current default destination does not add a duplicate history entry; selection by pointer and keyboard has the same result.
- After navigation, focus moves to the new page heading. A narrow-screen navigation menu closes after accepting a destination.

## Preview and verification

The [shared shell source](../previews/shell.navigation.area.open/ShellPreview.vue) uses Acorn Vue with a local route manifest, labeled placeholders, and demo context. [Project evidence and boundaries](../../PROJECT_PLAN.md#app-shell-preview-v1) cover the source inspection, proposed routes, local browser checks, and remaining auth work. No live session, customer data, or SDK operation is used by this preview.

Planned combination coverage:

- destination: all three product areas
- input: pointer; keyboard; modified click

Acceptance checks for the mapped browser definition:

1. Open each area and verify its default route, heading, section links, and active state.
2. Activate an area link using Enter; verify the same result and visible focus.
3. Check modified/new-tab activation retains its native destination without changing the current tab.

Local preview checks are evidence of the composition only. The production implementation and the mapped authenticated browser test remain future work. User preview approval is required before promoting this composition into the app.

## Shared shell composition

AppLayout has two direct children: Acorn Navigation in the application-navigation slot and Acorn MainWorkArea in the default slot. There is no shared header or workspace wrapper above MainWorkArea. MainWorkArea places a section-navigation region beside its active page, with an Acorn SurfaceHeader fixed above the area's scrolling Acorn Navigation. Section, page, and drawer SurfaceHeaders share the SNC-SPA treatment from the app theme; page descriptions live in the body. SurfaceHeader owns page chrome, including the narrow-screen menu button; Box and Stack own page/drawer inset and gaps; Navigation owns native link presentation, compact mode, and primary/custom/bottom regions; EmptyState supplies the placeholder result; Drawer supplies the narrow-screen menu. The host owns routes, history, visible selection, and page focus. No second router or SDK transport is introduced into the application by this preview.

The primary areas are Agent Lab, Agent Configuration, and Agent Context. They default respectively to Experiments, Agent, and Files. Each area's primary link opens its default; remembering the last page per area is not part of v1. Demo workspace context and the local product/scope switcher occupy Navigation's custom-content region. The scope control is available in the navigation drawer on narrow screens. Hierarchy records are local preview fixtures; connected selection and administration remain separate work.

The external preview toolbar changes simulated administrator/member visibility. Cost and Usage follow the source's admin-only navigation. This selector does not grant real permissions. The preview has no account menu, fake sign-out action, hierarchy mutation, or authentication bypass.

The local preview starts at `/lab/experiments`; production remains on its current sign-in/callback entry and root-only safe return guard. Production route registration, guarded workspace entry, and safe post-login destinations must be integrated together after the relevant preview approvals.

The [scope-switching update](../../PROJECT_PLAN.md#scope-switching-in-the-shell-preview) adds a draft picker to the shared workspace context. Choose a product, optionally choose child scopes, and Apply context. Cancel or dismiss to keep the current context; changing a parent clears draft descendants. The selection stays consistent across areas and keeps the current page open. Product level means the product root. Department/Team names are illustrative metadata, and preview selection resets on reload. Its four hierarchy behaviors have separate briefs and pending approval; no live scope propagation is claimed.

Current [desktop screenshot](../previews/shell.navigation.area.open/preview-v3-desktop.png), [narrow screenshot](../previews/shell.navigation.area.open/preview-v3-mobile.png), and [menu screenshot](../previews/shell.navigation.area.open/preview-v3-menu.png) show the revised two-child shell composition. Rendered checks confirm no header above MainWorkArea, all eighteen page destinations, the 72 px compact rail, and narrow-screen focus/menu behavior at 390 × 844 and 320 × 568. The preview type check and standalone build pass.

Run with supported Node (22.23.4 used here):

```sh
node node_modules/vite/bin/vite.js --config docs/previews/shell.navigation.area.open/vite.config.ts
```

The preview config disables environment-file loading and does not load Wrangler. The dedicated local port is 5187. Review all thirteen shell behavior rows against this one concrete revision; each retains its own approval and eventual browser-test mapping.
