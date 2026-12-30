# AgentFlow Standalone Admin

A standalone AgentFlow Admin app built with Vue and the Acorn Vue component bindings. The sign-in entry at `/` starts login at the configured identity provider: Auth0, or any OpenID Connect provider. Callback completion uses the shared sign-in client and returns to a guarded app route. Live routes require successful server workspace authorization.

The Cloudflare Worker serves the app and exposes browser-safe runtime configuration plus an AgentFlow API proxy. Live Agents reads and supported saves use `@es-agentflow/sdk` through that proxy. The app does not start live sign-in or connect to a tenant in preview mode.

## Install the packaged app

The [Admin package](admin-package/README.md) provides the compiled app, Node server and bundled SDK as one npm installation. To build a local candidate from a full checkout, run `pnpm pack:admin` in `web/` after a frozen install. Pass the printed tarball path to `pnpm test:admin-package` to verify it in an isolated consumer.

### Release the Admin package

The **Admin npm package** workflow builds and tests an archive on pull requests. For a release, configure npm trusted publishing for `@es-agentflow/admin` with this repository, `web-admin-package.yml` and the `client-packages` environment. The repository must have `NPM_PACKAGES_PUBLISH=true`. A release owner can then run the workflow from `main` with **publish** selected. The publish job uses the tested archive and the `core` tag. Consumers should pin the exact version in the workflow artifact.

The public Core SDK supplies the HTTP client, streaming operations, and generated wire types.
Standalone owns the response checks in `src/lib/responses/`. These preserve the UI's existing handling of dates,
saved revisions, missing fields, and structured errors. The checks were ported from the previously installed
SDK where the app relied on its behavior. When changing an endpoint, update the Core SDK pin and run the
affected standalone tests. `pnpm acorn:check-release` also checks the lockfile for the retired private SDK.
`pnpm sdk:check-contract` checks that the installed Core SDK and Acorn's adapter resolve to one copy.


Agents is implemented at `/configuration/agents`, with a five-column table and seven focused detail sections. Explicit preview mode loads sample records and resets changes on reload. Live mode reads the authorized SDK catalog, saved config, prompt blocks, resource assignments, ownership and scoped availability; supported saves require a confirming read. Model/reasoning selection, full Prompt Builder, creation and deletion remain separate workflows.

Agent Lab is available in explicit preview mode at `/lab/experiments` and `/lab/explorer`. Experiments has searchable, sortable saved comparisons and the approved full-work-area detail with pinned baseline, numbered runs, aligned saved turns and one shared composer. Explorer has owner/feedback filters, load more and a read-only conversation companion. Both load sample records through a validated, abortable repository; live Lab SDK reads and authoritative Explorer permissions remain future work. Sending, candidate configuration, mode changes and experiment creation are disabled.

## Shared web components

The [workspace and chat examples](examples/element-hosts/README.md) show vanilla JavaScript, React 19 and Vue 3 integrations with the same two custom elements. The workspace renders the admin screens in the host. Chat uses the same conversation surface whether embedded on its own or opened inside the workspace. Once the version in the examples has been published, install that exact version from public npm as `@es-agentflow/workspace`.

Standalone uses Vue for its own site. The elements build compiles the same screen templates and binds their helper imports to the plain JavaScript DOM renderer in `scripts/dom-target`. Its modules manage reactive state, template helpers, DOM properties, event listeners, and component lifetimes. Only the optional Vue adapter imports Vue in the distribution. All builds share the pinned Acorn components. Check the generated helper calls when upgrading the compiler or Acorn. New helpers need native implementations and browser coverage.

Run `pnpm test:elements` to build the library, install its tarball outside this checkout and exercise each host in Chromium. Run `pnpm test:elements:browser` for the [shared admin, chat and access scenarios](scripts/element-browser-tests.txt) against the built vanilla entry. Use `AGENTFLOW_TEST_ELEMENTS=1 AGENTFLOW_LOCAL_TEST_PORT=5196 pnpm test:browser <spec>` to exercise other Standalone scenarios against that build. The local server replaces the site entry with the built package for these runs. For the test-only panel scenes, `pnpm test:elements:panels` compiles the native renderer with the local browser fixtures. See the [renderer notes](scripts/dom-target/README.md) for maintenance and test boundaries.

### Workspace releases

The [Workspace package workflow](../.github/workflows/workspace-package.yml) verifies relevant pull requests. To verify any revision manually, run it with the version field empty. CI packs once, tests that tarball in isolated hosts and runs the shared Playwright scenarios on Standalone, vanilla JavaScript, React and Vue. These jobs have read-only repository access. Pushes and merges never publish the workspace package.

Before enabling releases, a package and repository administrator must complete these steps.

1. Create the `workspace-package` GitHub Actions environment in `esconsulting-io/agentflow`. Restrict deployments to `main` and configure required release reviewers.
2. For a new npm package, follow the [first publication procedure](../docs/sdk-generation.md#set-up-public-npm) with explicit release authorization. Use the tested `workspace-distribution` artifact from a successful verification run on `main`, public access and the `next` tag. The private GitHub package is independent.
3. Configure [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/) for `@es-agentflow/workspace`. Allow GitHub Actions to publish directly from `esconsulting-io/agentflow`, workflow `workspace-package.yml`, environment `workspace-package`. No stored npm token is needed.
4. Set the repository Actions variable `WORKSPACE_PACKAGES_PUBLISH` to `true`. Remove it to disable releases.

For each release, update [workspace-package.json](workspace-package.json) and the example pin together in a reviewed PR. Use a fresh version and align the example SDK and Acorn pins with [package.json](package.json). Run the element checks above and wait for green CI. After merge and explicit release authorization, dispatch **Workspace package** on `main` with the exact version. Confirm the run's commit and version before approving the environment.

Only the publish job can request an OIDC token. It verifies the tested archive and publishes it to public npm under `next`. It downloads the exact version, compares SHA-256 digests and checks a clean consumer install. If a post-publication check fails, inspect the registry before retrying. Never overwrite a published version. Each host adopts the release separately.

## Administration workflows

The authenticated host supports these workflows after server-authorized tenant and scope selection. Each also has an explicit synthetic preview.

| Route | Workflow |
| --- | --- |
| `/configuration/tools` | Integrations, MCP servers, discovery, tool and module authoring, availability and guarded tests |
| `/configuration/model-access` | Tenant-wide providers, explicit source activation, model availability and embedding policy |
| `/configuration/cost` | Usage, budgets, reports, user caps and supported scope policies |
| `/context/knowledge-bases` | List/detail, file or URL creation, operation recovery, source files, indexed content, document preview and retrieval |

Unknown write outcomes retain their original operation for supported independent recovery. Knowledge Base source deletion uses the generation observed with the displayed file and rejects stale replacements.

## Theme

Acorn supplies the Chat reasoning disclosure and the lines connecting tool and agent step icons.

Acorn supplies the Content Preview header variant for skill file readers, with the filename and view controls in one row.

Acorn's ResourceAssignment details presentation preserves supplied row order until sorting is requested, separates bounded descriptions from single-line identities, uses native small icons and row menus, and retains availability consequences beside the identity when descriptions collapse. It exposes the inspected identity's expanded state and opener so details return focus to the correct button or row. P12 uses its native drawer and keeps pending, failed and confirmed feedback with the assignment.

Chat uses Acorn’s `--acorn-chat-workflow-background` token. The shared workflow owns the canvas for live, retained and authoring conversations; application CSS does not override its color.

The shared Chat mounts expose `showConversationInfo` as an opt-in for hosts. Standalone Chat enables it for verified tenant admins with access to a saved conversation. The popover reads owner, cost, messages, tool calls, artifacts, and span on open and shows context utilization when available.

Acorn centers InformationList labels beside a single Badge, matching Switch and Checkbox alignment. Narrow layouts retain native stacked label/value rows.

The response-format and saved-agent editors choose the `xs` gap for their compact ButtonGroups.

SettingsSection shows settings content directly in a visible section; use its framed card by default and its plain form variant when appropriate. Model Access explicitly uses split sections. Agent Config places labels beside compact fields when space allows and above multiline fields. Settings sections stay expanded so people can scan and compare routine settings. Use plain Disclosure for task-specific content such as optional creation fields, expandable records, or technical details; omit the section variant. Model Access retains its Source, Providers and Embedding tabs. Usage and Cost use Acorn's default 40px grouped tab row with the range selector at its inline end. Cost range refreshes preserve the existing chart, scroll position and current-month budget scope. Cap editors replace the displayed value and return to the updated value after confirmation. Released Acorn keeps Select labels synchronized after discard.

The app pins the Acorn dependencies and overrides to the published Acorn 0.87.184 stable release on npm (`@es-agentflow/acorn-ui-*`) and installs it without patches or registry credentials. Live chat uses Acorn's searchable panel to exclude unavailable models. Agent and lab menus receive only selectable choices. The document root opts into dropdown filter chips (`data-acorn-filter-chip-presentation="dropdown"`); `src/theme.css` sets the drawer widths and `src/surface-motion.css` maps the workspace motion onto Acorn's surface motion tokens. Acorn restores picker opening when a compact filter gains additional options. Acorn provides report exports, Settings row spacing, and inline artifact hover. Acorn supplies the 14px text and 20px line height shared by default and compact tables. Default badges use 13px text. Acorn EmptyState also supplies the layout for chat list and conversation retry states. AgentFlow uses the application theme included in Acorn Elements. The optional neutral stylesheet would replace the application palette with the older gray preset. Set `data-theme="dark"` to select Acorn's shipped dark palette. Acorn supplies settings components, disabled-action tooltips, shared field and card shadows, and the compact Vue filters.

Shadowed light ReportCard and framed ContentSection surfaces use a 1px outer ring with elevation and a transparent layout border, producing one crisp edge. Flat, dark and forced-color surfaces retain their visible borders. Control shadows remain independent.

Standalone maps its light primary background to the theme's link color with white text and icons. Acorn darkens the fill on hover and press to keep the white labels readable. DataTable activates supplied identity controls, so tool rows have native hover and click behavior while switches retain independent actions.

Standalone maps Acorn’s public heading tokens to `sm` 13/18px, `md` 14/20px, `lg` 16/24px, `xl` 20/28px and `2xl` 24/32px. Headings retain their medium weight and body text keeps its existing scale.

Usage Overview and Latency use Acorn metric cards. The compact theme maps the metric value size to its 24px heading token.

The app and shell preview consume Acorn's shared semantic palette for navigation surfaces, text, hover, selection and keyboard focus. They do not override Navigation colors. Use existing palette tokens for visual changes; new colors require an explicitly approved design-system addition.

Acorn keeps empty Panel header regions hidden during resize measurement and stabilizes equivalent fractional Disclosure insets. This prevents resize feedback when Mentions details, search results and narrow RTL disclosures update.

Acorn omits focus outlines on structural MainWorkArea and Panel regions and passive Heading titles with `tabindex="-1"`. Keyboard scrolling, focus return and visible focus indicators on controls remain available.

Presentation stays with Acorn's native fonts, borders, corners, focus, spacing and control sizing. Use Acorn's supported variants and sizes. Application CSS supplies viewport geometry, region widths, scrolling, responsive arrangement, accessibility positioning and content layout.

Ordinary collection, settings, report and placeholder pages use Acorn Heading's `xl` page-title style inside their supplied page composition. Collection owns its existing title; SettingsPage requires one and keeps its visual size independent of heading level. Access checks and content failures retain the title. Chat, conversation panes, full-width editors and companion Panels keep their activity-specific headers. See the [app title guidance](.agents/skills/acorn-ui-product-design-extension/SKILL.md#ordinary-page-titles).

Supplied content uses Acorn Heading, Text, Badge, Avatar, and InformationList. `src/components/AcornTypography.ts` re-exports Heading and Text from the released Vue package for existing app imports.

AppLayout retains application navigation and MainWorkArea as its two primary children. Application-level detail splits live directly within that MainWorkArea. SurfaceHeader owns its native inset, row sizing and scroll-aware bottom fade, including inside Panel. The shared package shows a fade only over an adjacent overflowing pane that has scrolled beneath its header; returning to the top clears it.

Application Navigation supplies Acorn's marked header, primary, custom and footer regions. Acorn aligns its header with adjacent SurfaceHeaders through their shared medium-control row budget and block inset, keeps the supplied SVG mark in a 28px logo box, owns the 6px link inset, and anchors the full-width utility footer. Its native toggle receives the directional collapse/expand glyph; Vue owns the boolean state and click action. The app and shell preview share `src/assets/acorn-ai-mark.svg`. AppIcon renders the shared Acorn Tabler SVG artwork and follows each component's supplied-icon placement contract.

Agent collections use MainWorkArea's `shell-navigation` variant; agent details use `resource-detail-with-navigation` with one shared resource header. Complete SurfaceHeaders are supplied through `surface-header` and `navigation-header`, and bodies use `main-content`. Standard bodies, including Agents, Skills, Usage and Cost, use native `AcornMainContent variant="constrained"` and MainWorkArea's `main-content-scroll="auto"`. MainContent owns the shared responsive inset and centered cap; there is no additional page Box. Usage and Cost keep the page title, shared controls and page-level tabs in one MainContent through SettingsPage. The tabbed Tools page uses generic composition so its SurfaceHeader remains the direct Acorn Tabs tablist; each catalog's existing body scroller contains constrained MainContent, and the workspace split stays outside Tabs. The [four component examples](https://github.com/esconsulting-io/agentflow-standalone-app/blob/d9a7e22d48efa9f48782b6778c3bdda0ae00f96f/prototypes/acorn-main-work-area/README.md) also exercise generic and resource-detail, with both scroll owners.

MainContent's `full-width` variant is available for bounded canvases and editors. It adds no global inset, chrome or scroller.

The Agent catalog composes Collection with DataTable. Released Acorn supplies compact record identities, header-only dividers and a visually hidden caption that names the table. The app keeps primary columns reachable on narrow screens and restores focus after closing record details.

## Run against a fresh local Core

This mode opens Chat directly against one local installation. It does not use Auth0, tenant switching, scope
directories, Cloudflare, or preview fixtures. Core still checks each request through its development principal.

Run `make up` at the repository root. It installs this app's packages, starts isolated storage and the API, and serves
the app; the [root README](../README.md#quick-start) lists its requirements and settings.

To run the app in its own terminal instead:

1. At the repository root, run `make local`. It starts isolated storage, migrates and seeds the database, and starts
   the API at `http://127.0.0.1:8001`.
2. Configure a real model-provider key in the root `.env.local` (ignored by Git) and restart the API, or use Model
   Access in the UI.
3. In `web/`, install and start the app:

```sh
# Node >=22.23.4 <25; the packageManager field pins pnpm 10.32.1.
# Until these packages are public, GitHub Packages read access is still required for installation.
corepack pnpm install --frozen-lockfile
corepack pnpm dev:local
```

Open `http://127.0.0.1:5173`. Select an available agent/model and send a message. Conversations are saved in Core's
local PostgreSQL volume and remain available after reloading the browser or restarting both applications.

If you start the app yourself and Core uses another port, set `AGENTFLOW_LOCAL_API_URL=http://127.0.0.1:<port>` before starting the app.
The target must be a loopback HTTP origin. The local proxy strips bearer, tenant, user-selection and scope headers;
all requests use Core's one configured local developer. Cross-origin browser requests are refused.
Local mode is a Vite development-server mode and cannot be built for deployment. Normal `pnpm dev`, `pnpm build`,
and the Cloudflare Worker retain the hosted authentication path.

The pinned Acorn package supports an explicit `localDevelopment` option only for loopback HTTP endpoints. It
still reads and binds the real identity returned by Core. The app-owned settings adapters use a separately
marked local session; authenticated hosted sessions never enable that bypass.

With Core running and a provider configured, `pnpm test:local` performs a connected browser check: direct local
entry, a real streamed response, reopening saved history after reload, no credentials or scope-selection headers,
and no tenant/scope directory calls. It creates and deletes its own conversation. This uses the configured model
provider and may incur a small inference charge. If Core is running with its scripted stack-test model provider,
use `AGENTFLOW_LOCAL_SCRIPTED_PROVIDER=1 pnpm test:local` to check the reply against the provider’s deterministic response. Set `AGENTFLOW_LOCAL_SCRIPTED_PROVIDER_URL` to its loopback HTTP origin to also exercise Stop against a slow turn and verify Core’s cancellation receipt.

With Core configured to call a live model provider, run the extended browser tests with:

```sh
AGENTFLOW_LOCAL_LIVE_PROVIDER=1 pnpm test:local
```

Use a development tenant with a working model selected for MainAgent. The tests make billable model calls.
They compare streamed text with the final reply, reload the conversation and ask a follow-up that requires its
history. A second conversation waits for real text before pressing Stop, verifies the cancellation receipt and
saved run state, then sends another message in that conversation. Both tests delete their conversations.

## Run locally

Requirements: Node `>=22.23.4 <25` and pnpm `10.32.1`. The Acorn UI packages (`@es-agentflow/acorn-ui-*`) and the AgentFlow SDK (`@es-agentflow/sdk`) are public on npm, so installing needs no registry token.

```sh
pnpm install --frozen-lockfile
pnpm dev
```

The default Wrangler configuration explicitly enables preview mode. The API remains disabled in preview. Without an explicit mode and complete live configuration, the Worker returns setup-required configuration. A failed or malformed runtime-config response is an error; it never silently becomes preview mode.

Run the full suite with `pnpm test`. The runtime/proxy tests need only Node; app SDK adapter tests also need the installed AgentFlow SDK. CI installs the pinned dependencies from npm and runs the full suite.

Run `pnpm lint:comments` to check for new code comments in JavaScript, TypeScript, Vue, CSS, HTML, SVG, Python, and JSONC. The baseline records existing comments by file and content. After a cleanup, run `pnpm lint:comments --prune` to drop unused entries. CI blocks growth after the baseline is established. Use [`/delete-comment`](.agents/skills/delete-comment/SKILL.md) to continue the cleanup and record decisions in [`adrs/`](adrs/).

Bugspray's UI review helpers, the canonical probes the browser checks run and the change description `describe-ui-review` and `tests/app-map.test.ts` use, live in `vendor/bugspray-ui-review` as an unedited release of `@esconsulting-io/bugspray-ui-review`. Installs, CI and deploys need no GitHub Packages token for them. To move to a new release, run `GH_PACKAGES_TOKEN=$(gh auth token) pnpm bugspray-ui-review:sync <version>` with a token that can read esconsulting-io packages, and commit the folder. `pnpm test` fails if a vendored file differs from the recorded release, so changes go to Bugspray first. `lint:comments` skips the folder. See [the decision](adrs/vendor-bugspray-ui-review-helpers.md).

Run local browser checks with `pnpm test:browser` (install Chromium with `pnpm exec playwright install chromium` if needed). They serve the real Vue entry and Worker configuration contract using fictitious settings, intercept the fictitious login/token boundary, and never contact Auth0. Callback checks use synthetic token responses; they do not count as connected identity or E2E verification.

Agent Lab's local browser suite maps 30 browse behaviors as `local/<Behavior ID>` and checks shared history, cancellation, unsaved-agent navigation, responsive scrolling and the explicit demo-runtime gate. These tests do not execute the separate `e2e/<Behavior ID>` connected mappings.

The SDK browser suite exercises the 27 approved Agents browse outcomes and four additional detail candidates as `sdk/<Behavior ID>` using the installed SDK and synthetic Core HTTP responses. It also checks session restoration, scoped authorization, persistence after reload, save failures and workspace switching. Use `AGENTFLOW_LOCAL_TEST_PORT=5203 pnpm test:browser` when another local task owns the default test port. These tests do not establish backend authorization, database persistence, or real-data acceptance.

The guarded `pnpm test:e2e` selects only `e2e/auth.signin.start`, requiring explicit user authorization and approved non-production public settings before starting a browser. `pnpm test:e2e:callback` separately selects `e2e/auth.callback.success`, additionally requiring explicit callback/code-exchange authorization through `AGENTFLOW_E2E_ALLOW_CALLBACK=true` and an operator to complete hosted login in each fresh visible browser context. Neither definition has been connected-executed. `pnpm test:e2e --list` discovers both without execution; `pnpm test:e2e:check` or `pnpm test:e2e:callback --check` only validates supplied prerequisite syntax without network access. Missing prerequisites fail instead of becoming skipped-pass. The required settings are defined in [prerequisites.ts](tests/e2e/prerequisites.ts), and [this decision](adrs/isolate-connected-verification.md) explains how connected runs stay isolated. Diagnostics are restricted and captured media/saved sessions are disabled. Tenant authorization remains separate from signed-in confirmation.

The Skills catalog uses native DataTable priority columns. Name and Available remain primary, descriptions clamp to two lines, and hidden metadata remains available in details. Acorn preserves minimum widths for primary and sorted columns in narrow containers. The catalog sets `selectedRowKey` for the inspected record.

## Icons

The app and workflow previews use Acorn's shared Tabler Outline SVG renderer through [AppIcon.vue](src/components/AppIcon.vue). Acorn owns the selected artwork and native/Vue rendering helpers; this app owns the typed purpose-to-icon mapping. No icon font or font stylesheet is required.

Use [AppIcon.vue](src/components/AppIcon.vue) with a named concept, such as `<AppIcon name="concept.feedback" />`. Add or change Tabler selections in [icon-map.json](src/lib/icon-map.json). The surrounding native control or text supplies the accessible meaning. Acorn buttons accept the component through `data-acorn-button-icon`. Headings use `data-acorn-heading-icon` for native centering and the shared small icon gap.

App-specific conventions live in the [Acorn product-design extension](.agents/skills/acorn-ui-product-design-extension/SKILL.md). Tabler's MIT notice lives in [public/THIRD_PARTY_NOTICES.txt](public/THIRD_PARTY_NOTICES.txt); Vite copies it into the deployed assets alongside the SVG assets.

Saved records use [RecordIcon.vue](src/components/RecordIcon.vue), or TableRecordIdentity's `record-icon` prop, to display their configured icon, emoji, image and color. Preserve SDK icon metadata with `sdkRecordIcon`; use a category icon as the fallback when no supported saved graphic is available. Acorn ResourceAssignment accepts outline names only, so it uses the saved outline or the section fallback.

## Configure shared Auth0 sign-in

Set these values in `wrangler.jsonc` or the Cloudflare Worker environment for the shared environment client/API. Set `APP_PREVIEW_MODE` to `false` to enable sign-in initiation. A fixed customer tenant or organization is not required. Tenant identity comes from the backend's verified user context; standalone services can also expose the authorized tenant selection described below.

```jsonc
"vars": {
  "APP_NAME": "AgentFlow",
  "APP_SLUG": "agentflow-standalone-app",
  "APP_PREVIEW_MODE": "false",
  "AUTH_PROVIDER": "auth0",
  "AUTH_REQUIRED": "true",
  "AUTH_CALLBACK_PATH": "/auth/callback",
  "AUTH_LOGOUT_PATH": "/auth/logout",
  "AUTH0_AUDIENCE": "<API audience>",
  "AUTH0_CLIENT_ID": "<Auth0 SPA client ID>",
  "AUTH0_DOMAIN": "<Auth0 tenant domain>",
  "AGENTFLOW_API_URL": "https://<your AgentFlow API>",
  "AGENTFLOW_SCOPES": "agentflow:admin agentflow:conversations agentflow:agent:chat"
}
```

Register the deployed app origin and `/auth/callback` in the Auth0 SPA client's allowed callback URLs, and register the origin in its allowed web origins. Live mode requires `AUTH_REQUIRED=true`. Callback/logout paths must be non-root paths outside `/api/`. The API URL must be an HTTPS origin with no credentials, path, query, or fragment. Enable refresh-token rotation/offline access for the shared SPA client/API as required by the approved auth model. The Auth0 SDK caches tokens in `localStorage`, so a reload or a tab the browser discarded while asleep restores the session from the rotating refresh token instead of a third-party-cookie session check. Configure refresh-token rotation with reuse detection, an inactivity lifetime of about 14 days and an absolute lifetime of about 30 days. Sign-out clears the cache. Core still authorizes every workspace request; see [Persist the Auth0 token cache](adrs/persist-the-auth0-token-cache.md). A profile alone does not grant workspace access.

The optional `AUTH_CLAIM_NAMESPACE` is the prefix of your identity provider's custom access-token claims, such as `https://example.com/`. Use the same value as Core's claim namespace. The app reads `<namespace>tenant` for the workspace label and `<namespace>permissions` for analytics access. Without it, the app reads only the standard `scope` and `permissions` claims.

The optional `AGENTFLOW_PROXY_PATH` must be a local prefix below `/api/`, distinct from `/api/runtime-config`; the advertised prefix and Worker routing use the same validated value. Only AgentFlow `/api/v1/*` suffixes are proxied. The Worker forwards the bearer token and supported request headers. It strips caller identity headers and cookies. The backend authorizes the active tenant from the verified token. The SDK's four `X-AgentFlow-Scope-*` selection headers (Provider, Type, Id, Path) pass through unchanged for backend validation, including incomplete selections; they do not establish tenant or user identity. Preview/setup requests receive 503; live requests without a bearer token receive 401. Authenticated responses are never cached.

The optional `AGENTFLOW_FEATURE_KNOWLEDGE_BASES` turns the Knowledge Bases section of agents off when it is set to `false` (any case). Unset, or set to anything else, the section is on and the runtime configuration is unchanged. It is this app's own setting: AgentFlow has no such flag, and it hides the section and its catalog requests only. An agent keeps the knowledge bases it already has. Preview mode ignores it and shows every section of the demo data.

Whether a signed-in user may manage agents is read from their access token the way AgentFlow reads it (the `scope` claim and the permissions claims, with wildcards). Only a token that is known not to carry `agentflow:admin` makes the workspace view-only; a token the app cannot read is treated as able to manage, and AgentFlow's own refusal is then what the page reports.

Keep the Wrangler compatibility flags `enable_request_signal` and `request_signal_passthrough` enabled so client cancellation reaches the incoming request signal and the proxy's upstream fetch.

## Sign in with any OpenID Connect provider

`AUTH_PROVIDER=oidc` signs users in through any provider that publishes an OpenID Connect discovery document: Keycloak, Okta, Microsoft Entra ID, Auth0 and others. Register the app there as a public (single-page) client with the authorization code flow and PKCE, `<app origin>/auth/callback` as a redirect URI, the app origin as a post-logout redirect URI, and the app origin allowed for cross-origin (CORS) requests. The other settings in the section above stay the same.

| Variable | Required | Meaning |
|---|---|---|
| `OIDC_ISSUER` | yes | The issuer exactly as the discovery document gives it, including any trailing `/`. `https`, or `http` on a loopback host. |
| `OIDC_CLIENT_ID` | yes | The public client's ID. The app never uses a client secret. |
| `OIDC_PROVIDER` | yes | The same value as `provider` in Core's `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` entry for this issuer. It is part of every user's principal ID, so it must not change later. |
| `OIDC_AUDIENCE` | no | Sent as the `audience` sign-in parameter for providers that select the API that way, such as Auth0. Keycloak and Okta set the audience on the provider side. |

The access token must be a JWT whose `aud` is one of the `audiences` in that Core entry. See [Core's authentication guide](../docs/authentication.md).

Keycloak, with Core's entry `{"issuer": "https://idp.example.com/realms/acme", "audiences": ["agentflow-api"], "provider": "keycloak", "discovery": true}`:

```sh
AUTH_PROVIDER=oidc
OIDC_ISSUER=https://idp.example.com/realms/acme
OIDC_CLIENT_ID=agentflow-web
OIDC_PROVIDER=keycloak
```

Okta, with a custom authorization server whose audience is the one Core accepts:

```sh
AUTH_PROVIDER=oidc
OIDC_ISSUER=https://your-org.okta.com/oauth2/default
OIDC_CLIENT_ID=<client ID>
OIDC_PROVIDER=okta
AGENTFLOW_SCOPES="offline_access"
```

Auth0 through the generic client. `OIDC_PROVIDER=auth0` keeps every existing principal ID. Users sign in once more after the switch:

```sh
AUTH_PROVIDER=oidc
OIDC_ISSUER=https://your-tenant.us.auth0.com/
OIDC_CLIENT_ID=<SPA client ID>
OIDC_AUDIENCE=https://api.example.com
OIDC_PROVIDER=auth0
AGENTFLOW_SCOPES="offline_access agentflow:admin agentflow:conversations agentflow:agent:chat"
```

- `AUTH_PROVIDER=auth0` with the `AUTH0_*` variables is deprecated and keeps working unchanged. Setting any `AUTH0_*` variable together with any `OIDC_*` variable in the table above is an error, even when one is empty: the container does not start, and the Worker answers every request it handles with `500` and `auth_settings_conflict`, naming the variables.
- Sessions renew with a refresh token. The app asks only for `openid profile email` and `AGENTFLOW_SCOPES`, so add `offline_access` there when the provider needs it to issue one (Auth0, Okta, Entra ID). Without a refresh token, users sign in again when the access token expires. Turn on refresh-token rotation.
- Sign-out ends the provider's session when discovery lists an `end_session_endpoint`. The app sends no token in that URL, so a provider such as Keycloak may ask the user to confirm.
- `?organization=` sign-in links work only with `AUTH_PROVIDER=auth0`.

The design is in [Sign in through any OpenID Connect provider](adrs/sign-in-through-any-oidc-provider.md). To try it against a local Keycloak and Core, see [tests/oidc](tests/oidc/README.md).

## web-dev tenant switching

Set `AGENTFLOW_TENANT_SWITCHING=true` on the web-dev Worker when its Auth0 client and API are ready for the standalone access extension. The Worker then forwards the selected tenant as `x-agentflow-tenant`. The extension checks it against the verified user's grants and admitted tenants.

The app loads the allowed tenant list after sign-in. Admins use the existing Agents workspace in the selected tenant. Members browse the authorized hierarchy and exchange their Auth0 token for a scoped session before seeing the agent catalog. A member with only Team access can browse the Team’s ancestors but cannot open them as workspaces. Changing tenants aborts pending requests and clears the prior scope and catalog.

For connected web-dev QA, sign in through the approved SPA with one test user who is an admin in tenant A and a member in tenant B. Use the extension’s scope-grants API to prepare the assignments. Open A, switch to B without another sign-in, and open an assigned Team. Check sibling denial and revoke the grant before reopening the Team. Use a separate approved ES Super Admin to verify access to an ungranted admitted tenant and confirm the audit event in that tenant.

## MCP OAuth connections

Add the standalone app’s origin to Core’s `MCP_OAUTH_COMPLETION_ORIGINS` when enabling MCP OAuth. After the provider returns to Core, Core redirects the popup to `/mcp/oauth/callback` on the app. The signed-in tab that opened the popup completes the connection and checks the saved credential.

## Backend ownership

The Python directory extension, migrations, backend verification and hierarchy operator CLI belong to the separate `standalone-agentflow-extension` package, starting with release v0.1.1. This app owns the Vue frontend, Worker proxy and API-consumer tests; its tests and build require no Python, Docker or Core source checkout.

The release preserves distribution `standalone-agentflow-extension`, module `standalone_agentflow`, extension ID/provider `standalone-agentflow`/`standalone`, `/api/v1/standalone` routes and payloads, environment contracts, and migration revisions `standalone_agentflow_0001` → `standalone_agentflow_0002` in the same extension-owned schema. Existing IDs, hierarchy paths and revision checks remain compatible. The release's compatibility receipt records immutable source/Core pins, wheel checksum, unchanged migration hashes and the disposable-database upgrade check.

Run hierarchy administration from the extensions checkout using its operator instructions. The `pnpm directory` command and its implementation/tests no longer live in this app. Keep the browser-facing SDK and consumer contracts here. Source relocation does not provision tenants, run remote migrations or activate the extension in any environment.

## Cloudflare

### web-dev

`.github/workflows/web-deploy-dev.yml` deploys the Worker `agentflow-web-dev` to the web-dev site. It runs after a merge to `main` that changes `web/`, a `web-*` workflow or the `install-web-dependencies` action. After a failed deployment, resolve the cause and merge a fresh revision so the workflow validates and deploys it on its first attempt. A newer web deployment run supersedes the previous one; a later merge that only changes Core does not.

`https://standalone-dev.useagentflow.co` and the Worker `agentflow-standalone-app-es-dev` belong to the old [agentflow-standalone-app](https://github.com/esconsulting-io/agentflow-standalone-app) repository. Never deploy to them, rename them or detach their domain from here.

After an ES dev API outage, check that `/openapi.json` on the configured API returns HTTP 200 and lists the tenant access, scope grants, products, and scopes endpoints before merging the next release revision. Before publishing, the workflow also checks the agent list and detail response fields against the web parsers and required Core fields. An older API returning `retrieval_mode` once made the entire Agents table fail despite HTTP 200. Run `curl -fsS "$AGENTFLOW_API_URL/openapi.json" | node scripts/ci/web-dev-api.mjs` from `web/` to diagnose a blocked release. Coordinate breaking changes with the backend rollout and verify the Agents table and a detail page in a signed-in workspace. This check covers top-level fields, not nested values or authorization.

The `web-dev` GitHub environment deploys from `main` only. `scripts/ci/deploy-config.mjs` adds these environment variables to the generic build, and the deployment stops when one is missing:

| Variable | Value |
| --- | --- |
| `CLOUDFLARE_ACCOUNT_ID` | Account that owns the Worker and its zone |
| `WEB_DEV_WORKER_ORIGIN` | HTTPS origin of the site, directly below the zone |
| `AGENTFLOW_API_URL` | HTTPS origin of the AgentFlow API |
| `AUTH0_DOMAIN` | Auth0 tenant domain |
| `AUTH0_AUDIENCE` | Auth0 API audience |
| `AUTH0_CLIENT_ID` | Auth0 SPA client ID |
| `AUTH_CLAIM_NAMESPACE` | Custom claim prefix, ending in `/` |

`CLOUDFLARE_API_TOKEN` is an organization secret. For the first deployment, the Cloudflare token needs permission to create the Worker in the account. Scope Workers Routes Write, Zone Read, and DNS Read to the site's zone.

In the Auth0 SPA client, add `<site origin>/auth/callback` to Allowed Callback URLs and the site origin to Allowed Logout URLs and Allowed Web Origins. Keep the `standalone-dev` and localhost entries.

The workflow verifies that the custom domain is available or already attached to this Worker in the active zone. It checks the API routes for tenant discovery, scope creation, and grants, then verifies the live Auth0 and tenant-switching configuration after publishing.

### web-chat

`.github/workflows/web-deploy-chat.yml` deploys a second Worker, `agentflow-web-chat`, for a site where every signed-in user can only chat. It runs only when someone dispatches it on `main`. A merge never deploys it. It can use a different API and sign-in provider from web-dev.

The `web-chat` GitHub environment holds its settings. Allow only `main` to deploy to it. The deployment stops when a required variable is missing or malformed:

| Variable | Value |
| --- | --- |
| `CLOUDFLARE_ACCOUNT_ID` | Account that owns the Worker and its zone |
| `WEB_CHAT_WORKER_ORIGIN` | HTTPS origin of the site, directly below the zone |
| `WEB_CHAT_VISIBILITY` | `closed` while Cloudflare Access protects the site, `open` when it is public |
| `WEB_CHAT_NOTICE` | Plain text shown above every page: one line, 1 to 300 characters |
| `AGENTFLOW_API_URL` | HTTPS origin of the AgentFlow API |
| `AGENTFLOW_SCOPES` | Scopes to request, separated by spaces. Tenant-admin scopes are refused. `agentflow:conversations` is enough for chat; add `offline_access` when an OIDC provider needs it to issue a refresh token |
| `AUTH_PROVIDER` | `auth0` or `oidc` |
| `AUTH0_DOMAIN`, `AUTH0_AUDIENCE`, `AUTH0_CLIENT_ID` | Required with `auth0`, ignored with `oidc` |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_PROVIDER` | Required with `oidc`, ignored with `auth0`. See [Sign in with any OpenID Connect provider](#sign-in-with-any-openid-connect-provider) |
| `OIDC_AUDIENCE` | Optional with `oidc` |

It uses the same two organization secrets as web-dev, and the Cloudflare token needs the same permissions on this site's zone. In the sign-in client, allow `<site origin>/auth/callback` as a callback URL and the site origin as a logout URL and web origin. The access token must name the tenant by itself, because the app sends no organization when it starts sign-in.

Keep the site closed until its owner approves opening it:

1. Before the first deployment, create a Cloudflare Access application for the whole hostname that allows only the people who test it.
2. Set `WEB_CHAT_VISIBILITY=closed` and dispatch the workflow. It publishes the app only after Access answers for the hostname, and checks again afterwards. On the first deployment it attaches the hostname to an empty Worker that answers 503, because a hostname without a Worker cannot be checked.
3. To open the site, remove the Access application, set `WEB_CHAT_VISIBILITY=open` and dispatch the workflow again. It then compares the public configuration with the variables.

The check proves that an anonymous visitor meets the Access sign-in. It cannot see whom the Access policy admits, so review that policy yourself.

Access closes the site, not the API. Someone with a login can call the API directly, so the API must limit what that login may do.

### Notice and chat-only settings

Both Worker settings are off by default and work on any deployment:

- `APP_NOTICE` shows plain text above every page, including the sign-in page. Markup is not interpreted. An empty value shows nothing.
- `AGENTFLOW_WORKSPACE=chat` offers only Chat, to any user of the token's own tenant. Every other address opens Chat, and the app makes no tenant-admin request. It cannot be combined with `AGENTFLOW_TENANT_SWITCHING=true` or with the `fixed` and `standalone` tenant modes. It hides pages and grants or removes no access.

An invalid value shows the setup page instead of the app.

### Worker build

The app uses Cloudflare's Vite plugin and Workers Static Assets. Wrangler deploys the Worker and SPA together.

```sh
pnpm cf:dev
pnpm deploy:dry-run
pnpm deploy
```

`pnpm deploy` publishes the preview-mode Worker `agentflow-web`. A remote build that runs `pnpm install` needs no registry token.

## Container image

`web/Dockerfile` runs the app on Docker, Kubernetes or ECS without Cloudflare, using the same request handler as the Worker. [Run the web app as a container](docs/container.md) covers the build, settings, a Compose example and releases.

## Table guidance

Management tables share compact inline identities, single-line names, complete words, numeric alignment and trailing row menus. The [table guidance](.agents/skills/acorn-ui-product-design-extension/SKILL.md#tables) covers responsive widths, descriptions and accessible interactions. The tables select compact identity sizing and visually hidden captions through the released Acorn APIs.

Integrations uses Collection with a priority DataTable, retaining identity and connection status on narrow screens; the detail panel exposes all saved status and description values. Acorn DataTable provides `rowActivation: 'request'` for keyboard rows and a cancelable `data-table-row-activate-request` with `{id, row}`. Integrations accepts that request and restores focus to its row; unhandled requests retain identity-button activation. Boolean row activation retains its existing pointer behavior. Acorn Dialog allows retained closed dialogs in inactive panes and rejects opening an unavailable host. Integration examples use CodeViewer's native copy action. Unknown connection tests keep their original public request facts and require an explicit local review before another test; review and saved-state recovery never send a test themselves.

## Use one tenant on the hosted API

This path runs the UI locally with real Auth0 and the deployed API. It needs no local Core/database. Configure
public settings in the ignored `.dev.vars` file, alongside the existing Auth0 SPA values:

```dotenv
APP_PREVIEW_MODE=false
AUTH_PROVIDER=auth0
AUTH_REQUIRED=true
AUTH0_DOMAIN=<existing-auth0-domain>
AUTH0_CLIENT_ID=<existing-spa-client-id>
AUTH0_AUDIENCE=<existing-api-audience>
AGENTFLOW_API_URL=<https-origin-of-the-deployed-api>
AGENTFLOW_TENANT_MODE=fixed
AGENTFLOW_TENANT=<site-tenant>
AGENTFLOW_TENANT_SWITCHING=false
```

Run `corepack pnpm dev --port 5173 --strictPort` and use the already registered localhost origin. The site opens
Chat, has no tenant/scope selection and retains sign-out. The Worker pins the configured tenant and removes
hierarchical scope selectors. This mode does not grant access or support scoped member identities. `dev:local`
remains a separate no-auth mode.

What each mode needs from the backend:

| `AGENTFLOW_TENANT_MODE` | Backend | Tenant and scope |
| --- | --- | --- |
| `fixed` | AgentFlow Core | The configured tenant, at tenant level |
| `token` | AgentFlow Core | The token's own tenant. A scope hierarchy is offered only when Core reports a scope provider |
| `standalone` | AgentFlow Core with the standalone extension | Chosen from `/api/v1/standalone/access/tenants` |

`fixed` and `token` make no `/api/v1/standalone/*` request while a tenant is open without a hierarchy. Core's own
answers decide access: `GET /api/v1/settings` must name a tenant, which in `fixed` mode is the configured one, and
`GET /api/v1/admin/scopes/providers` is refused to anyone who is not a tenant admin. A member, whom Core refuses with
the code `tenant_admin_required`, gets Chat with the agents and conversations Core allows them, and no admin page. Any
other refusal, mismatch or unreadable answer keeps the workspace closed. Scope management appears only with the standalone extension.

## App-owned Vue artifacts

`src/artifacts/project-brief` is a complete app-owned example. Register trusted render functions in
`siteArtifactRenderers`, keyed by the exact backend type, and pass the registry to `AgentFlowConversation`.
The shared package owns selection, panel title/close, fallback rendering and lifecycle cleanup. The app validates
`artifact.content` and supplies its Vue body; content returned by a model never becomes executable source.
`canWrite` conveys the existing UI decision and does not authorize server mutations.

For an explicit connected test, open `/chat?artifactDemo=1` in fixed mode. Check the hosted prompt, then choose
**Enable project brief** to create `site_project_brief` and assign it to MainAgent in the configured tenant. An
existing different definition is refused. Send the displayed prompt in Chat, open the generated artifact, expand
milestones and reload the conversation. Registration changes the chosen tenant only after that button is used.
The fixture browser check (`pnpm exec playwright test --config playwright.vue-artifact.config.ts`) covers local
rendering, state and fallback behavior; it does not establish a real model or hosted backend succeeded.

The default Chat workspace shows conversation history. Open `/chat/conversations?layout=focused` for a single conversation without history or `/chat/conversations?layout=inbox` to start at the conversation list. Both layouts accept a `conversation` ID for a saved chat.

The renderer hook and Core-backed chat client ship in `0.87.184` from Acorn source
`88c8fb74f92f4836fb60cbee76756606c3b09ead`, installed as the public `@es-agentflow/acorn-ui-*` packages from npm. Standalone pins the Acorn packages together and applies no patches. Acorn chat uses `@es-agentflow/sdk@3.0.0-rc.4165`. The release record
in `docs/workflows/chat-ui-package-candidate.json` records the registry provenance. New checkouts use
`pnpm install --frozen-lockfile` with no registry token; no Acorn source checkout, local tarball preparation,
`ACORN_UI_DIR`, or `ACORN_REPOSITORY_READ_TOKEN` is required. The Acorn package release does not deploy this app.

## Acorn release and adoption

Use this sequence for every Acorn update:

1. Publish the coordinated Acorn packages through the producer's package-release workflow and verify the actual publication result. An exact prerelease such as `0.87.68-canary.1` is a release; a successful source build or skipped publish job is not. Preserve the selected stable/canary channel.
2. Open a standalone adoption PR against `main`. Pin all consumed Acorn packages and overrides to that exact version, regenerate `pnpm-lock.yaml`, and update `docs/workflows/chat-ui-package-candidate.json` and `docs/workflows/acorn-lint-candidate.json` with the source SHA, publication run and registry integrity. Do not carry Acorn patches: any behavior the app needs must be in the release. Preserve the compatible AgentFlow SDK pin unless its migration is included.
3. Verify a fresh `pnpm install --frozen-lockfile` using package read access alone, run `pnpm acorn:check-release`, and complete the app's static, unit, browser and packaging checks. Test affected behavior against the published package, including real chat/artifact reload when those contracts change.
4. Obtain the owner's required deployment approvals, then merge the consumer PR to `main`. The normal main pipeline validates and deploys its exact commit. Publishing Acorn alone neither upgrades nor deploys standalone or independently generated apps.

The release guard runs before dependency-cache restoration and after frozen installation, then again before Worker publication. It rejects non-exact or mixed Acorn versions, source substitutions in dependency overrides, unpublished release records, and lockfile entries whose versions, registry URLs or integrity differ from the release records. It also rejects Acorn entries in `patchedDependencies` (package manifest, workspace file and lockfile), Acorn patch files, and any pnpm hook file or setting. `pnpm acorn:check-installed` then downloads each locked Acorn package and compares every installed file with it, so an install script, hook or restored cache that edited Acorn also fails. CI runs that comparison after every install and again after the static build. Patches to other packages remain allowed. Normal workflows do not check out or rebuild Acorn source and do not use `ACORN_REPOSITORY_READ_TOKEN`.

### Change Acorn behavior

1. Make the change, with tests, in [Acorn UI](https://github.com/esconsulting-io/agentflow-ui-neutral). To try it here first, build Acorn and run `ACORN_UI_DIR=/path/to/agentflow-ui-neutral pnpm acorn:link`. This only replaces links in the ignored `node_modules` directory, so there is nothing to commit. `pnpm acorn:unlink` restores the pinned packages.
2. Publish an exact canary from Acorn UI.
3. Pin that canary here with the adoption sequence above.

Never commit local archive or link substitutions.
