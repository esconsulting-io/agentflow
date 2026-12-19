# Start sign-in

**Approved v1; local implementation complete; connected verification unverified.** Behavior `auth.signin.start`, parent `AUTH-01`, mapped test `e2e/auth.signin.start`. The [inventory](../behaviors.json) is canonical: definition reviewed, preview/approval approved, implementation `implemented_pending_connected_verification`, E2E unverified, human manual QA not started.

## Approval and Goal

On 2026-11-07 the user explicitly approved the concrete v1 definition/preview with “i approve.” [Approved preview source](../previews/auth.signin.start/SignInPreview.vue), [approved screenshot](../previews/auth.signin.start/preview-v1.jpg), and [implemented screen](../previews/auth.signin.start/implementation-v1.jpg).

The [dedicated implementation Goal](codex://threads/01a1b8af-b62a-7b71-8939-b19b1869b0f7) covers the signed-out entry, shared SDK redirect initiation, meaningful local coverage, and the mapped connected test definition. Its local scope excludes credentials and live Auth0 access. The connected workflow remains unverified; callback, session restoration, tenant resolution/onboarding, and directory isolation are separate slices.

## Behavior and implemented path

A signed-out user activates **Sign in**. The app starts the real Auth0 SPA SDK redirect transaction for the environment's shared client/API audience, preserving a safe application return destination. The browser opens hosted login. No tenant picker or deployment-wide organization is supplied; this action does not establish membership or authorize customer data access.

- [App.vue](../../src/App.vue) loads runtime configuration and displays the approved customer-neutral [Acorn Vue sign-in view](../../src/components/SignInView.vue). Native button semantics and keyboard operation belong to the button wrapped by AcornButton.
- Live configuration enables the action. Loading, unavailable settings/config fetch failures, pending redirect, and rejected initiation receive guarded support states. Pending disables repeat activation; failures allow retry without exposing raw SDK/server error text.
- [auth-session.ts](../../src/lib/auth-session.ts) shares one in-memory SDK client per environment configuration and delegates redirect/state/PKCE/renewal mechanics to the SDK. A changed client/audience/origin configuration cannot reuse the previous client's cache.
- [auth.ts](../../src/lib/auth.ts) uses that shared service for sign-in and the separately implemented [callback workflow](auth.callback.success.md); restoration/workspace entry remain unwired. The old persistent-token constructors and fixed tenant header were removed. This does not complete tenant authorization.
- The frontend/Worker runtime contract no longer advertises or requires a customer tenant or organization. Callback/logout paths are dedicated non-root paths outside the API prefix. Core remains responsible for authoritative identity and permission checks.

## Return destinations and scope

The only implemented application route is `/`. Its query and fragment are preserved, for example `/?view=all#settings`. Dot segments are normalized. Absolute/external destinations, network paths, backslashes/control characters, auth/API paths, and unimplemented routes fall back to `/`.

The preview's `/agents` destination was illustrative, not approval to ship that route. Add future known paths alongside their actual routes before allowing them as return destinations. Safe redirect handling and actual route availability are app-owned contracts; the SDK continues to own transaction state and PKCE.

No Core data request is needed to initiate login. A returned profile or successful redirect must not be treated as customer authorization. The backend directory's fixed-tenant binding remains unresolved foundation work, as recorded in the [plan](../../PROJECT_PLAN.md#auth0-and-hierarchy-foundations).

## Source evidence

The [pre-implementation comparison](../../PROJECT_PLAN.md#auth0-and-hierarchy-foundations) distinguishes the existing admin app's hosted-login/session-tenant approach from its legacy callback and persisted-state behavior. The implementation follows that shared-deployment model while applying the approved sign-in screen and proposed shared in-memory client ownership. The installed Acorn Vue Button binding documentation supplies the native-child contract; the project Acorn extension remains an empty scaffold.

## Verification evidence (2026-11-07)

| Check | Result and boundary |
| --- | --- |
| Regression reproduction | Before the runtime change, the new shared-deployment test failed because the Worker returned `setup_required` without a fixed tenant/organization. It passes after the change. |
| `pnpm test`, Node 22.23.4 | 38 tests passed. New coverage protects safe/known return paths, shared client ownership, audience changes, rejected initiation/retry, and shared runtime readiness. Existing proxy/CLI/directory tests also pass. |
| `pnpm test:browser` | 3 passed using the real Vue entry, actual Worker configuration generator, and explicit fictitious settings. The fictitious login host is intercepted; the real SDK generates code/S256 PKCE and the expected audience/scopes/callback without organization/tenant selectors. Configuration failure/retry and preview-mode denial are checked. This is local coverage, not connected E2E. |
| `vue-tsc -p tsconfig.json --noEmit` | Passed. |
| Frontend production build | Passed using `vite build --config tests/browser/vite.config.ts --outDir /tmp/agentflow-signin-build`. This uses the real frontend with a credential-free config and does not load Wrangler environment files. Full Worker deployment/build verification was not run. The build reports a bundle-size advisory. |
| Browser visual checks | Desktop and 390 × 844 renders inspected; [implementation screenshot](../previews/auth.signin.start/implementation-v1.jpg) saved. No prototype review controls are present in the production view. Human manual QA is still not recorded as complete. |
| Connected definition | `playwright test --config playwright.config.ts --list` discovers exactly `e2e/auth.signin.start` in [its spec](../../tests/e2e/auth.signin.start.spec.ts). The connected test was not executed. |

The environment already used local Acorn/Vue package links. The offline public test-runner installation removed the existing Acorn elements link; it was restored to its original local source before checks passed. No clean private-registry install or published-package parity is claimed.

## Connected verification and remaining conditions

[The guarded command](../../scripts/test-connected-signin.ts) validates explicit authorization and the approved public settings before starting Playwright. The default `pnpm test:e2e` selects only `e2e/auth.signin.start`. `pnpm test:e2e --list` discovers both that definition and the separate `e2e/auth.callback.success` without execution or configuration discovery. Callback execution is separately gated through `test:e2e:callback`; see its [runbook](auth.callback.success.md#deferred-connected-callback-run). `pnpm test:e2e:check` checks supplied sign-in prerequisite syntax without launching a browser or making a network request; success is not deployment verification. Missing prerequisites exit nonzero, without a skipped-pass result.

Execution needs **new explicit user authorization** to read the specified deployment's public `/api/runtime-config` and contact its approved non-production Auth0 hosted-login domain. The earlier preview/implementation approval excludes that access. Existing environment variables and browser sessions are not approval. Do not discover values from environment files, account sessions, or other applications. No account credentials or client secret are needed for this gate.

Supply these approved public values; the actual values remain unknown:

| Runner variable | Required value |
| --- | --- |
| `AGENTFLOW_E2E_ALLOW_AUTH0` | `true`, set only after explicit user authorization for these hosts. |
| `AGENTFLOW_E2E_ENVIRONMENT` | `non-production`, confirmed by the environment owner; a hostname alone cannot establish this. |
| `AGENTFLOW_E2E_BASE_URL` | HTTPS origin of an existing approved app deployment serving this implementation; no path, query, fragment, or URL credentials. Record the deployment/source revision with run evidence. |
| `AGENTFLOW_E2E_AUTH0_DOMAIN` | Approved Auth0 tenant or custom login hostname only; no scheme/path. |
| `AGENTFLOW_E2E_AUTH0_CLIENT_ID` | Existing shared public SPA client ID, with an enabled connection that presents hosted login. |
| `AGENTFLOW_E2E_AUTH0_AUDIENCE` | Exact registered non-production Core API identifier requested by that client. |
| `AGENTFLOW_E2E_CALLBACK_URL` | Exact allowlisted HTTPS URL on the app origin, ordinarily `<app-origin>/auth/callback`; callback handling itself remains unfinished. |
| `AGENTFLOW_E2E_SCOPES` | Explicit approved API scopes, separated by spaces/commas; an explicitly empty value is allowed. Do not copy example administrative permissions without approval. The SDK also requests `openid profile email offline_access`. |
| `AGENTFLOW_E2E_LOGIN_PATH` | Approved hosted-login path, such as `/u/login` or `/login`, excluding transaction query parameters. Subpaths are allowed. |
| `AGENTFLOW_E2E_LOGIN_SELECTOR` | Stable CSS selector for an actual visible login control on that page, such as `input[name="username"]` when the approved connection uses it. A generic page container is insufficient evidence. |

The environment owner must confirm the existing client is a public **Single Page Application**, uses Authorization Code with PKCE, and has the exact callback URL registered. Its allowed web origin is the app origin. The current SDK requests `offline_access`: confirm the approved client/API refresh-token and rotation/offline-access configuration rather than expanding permissions or editing the account during this check. [Auth0 application settings](https://auth0.com/docs/get-started/applications/application-settings), [SPA SDK configuration](https://auth0.com/docs/libraries/auth0-single-page-app-sdk), and [refresh-token prerequisites](https://support.auth0.com/center/s/article/How-to-Use-Refresh-Tokens-in-a-SPA) describe those settings. Their deployed values and any network/access gateway prerequisites remain unverified. Logout URL registration belongs to the later logout workflow.

The app's Worker also needs `APP_PREVIEW_MODE=false`, `AUTH_PROVIDER=auth0`, `AUTH_REQUIRED=true` (or omitted), matching `AUTH0_DOMAIN`, `AUTH0_CLIENT_ID`, `AUTH0_AUDIENCE`, `AUTH_CALLBACK_PATH`, and `AGENTFLOW_SCOPES`. `AUTH_LOGOUT_PATH` must be a valid non-root path outside `/api/`; it defaults to `/auth/logout`. Live readiness additionally requires `AGENTFLOW_API_URL` to be a valid HTTPS origin, and a valid `AGENTFLOW_PROXY_PATH` (default `/api/agentflow`). This gate makes no Core data request and does not establish upstream reachability or backend isolation. Neither `AUTH0_ORGANIZATION` nor a fixed customer tenant is supplied. Do not deploy or change these settings without separate authorization.

After approval, run under Node 22.23.4 or another supported version, supplying only the approved public variables above. Use `pnpm test:e2e:check` followed by `pnpm test:e2e`. The direct equivalents avoid package-manager configuration loading:

```sh
node --experimental-strip-types scripts/test-connected-signin.ts --check
node --experimental-strip-types scripts/test-connected-signin.ts
```

The wrapper launches the pinned Playwright runner with a restricted environment, one worker, no retries, no saved browser state, no downloads, and no traces/screenshots/video. It blocks diagnostic CLI overrides and forwards only fixed outcome/phase messages. The pinned runner's automatic page snapshot is disabled; error messages/stacks are sanitized before failure-context creation and outputs are not retained. A synthetic failure with a transaction canary in both the browser DOM and error verified this handling. Recheck that protection if Playwright is upgraded; [custom reporter behavior](https://playwright.dev/docs/api/class-reporter) is part of this boundary. Use the guarded command for live execution.

The [mapped test](../../tests/e2e/auth.signin.start.spec.ts) uses a fresh signed-out browser with no interception. Before clicking, it checks that the deployment's live configuration exactly matches the approved domain/client/audience/callback/API scopes. It checks the real `/authorize` request, code/S256 PKCE, state/nonce presence, exact scopes, and absent organization/tenant selectors. It then requires a successful main-document response on the approved hosted-login path and the approved visible login control. A 2xx/3xx `/authorize` response alone cannot pass. It stops before credentials, token exchange, or callback handling.

This run did not inspect real configuration values, use credentials, contact a live Auth0 account, exchange tokens, verify a callback, or exercise customer data. The test ID is defined, never skipped into a passing status. A real Auth0-issued identity and two-customer tenant-isolation verification remain prerequisites for declaring the connected auth foundation complete.

Return-destination equivalence classes are covered by focused unit cases; the local browser check protects the production UI-to-SDK handoff. Two-customer identity/membership, browser privacy restrictions, rotation/expiry settings, full Worker deployment, and actual role/tenant claim issuance remain unverified. Supporting configuration-unavailable and initiation-error outcomes have separate draft inventory rows; this implementation does not approve or pass them.

**Preparation evidence (2026-11-07):** 42 Node tests pass (the prior 38 plus four runner-prerequisite tests); 3 local browser tests pass; Vue type checking and the frontend build pass. The build retains its bundle-size advisory. Discovery returns exactly one mapped test. A forced synthetic browser failure was reached and its stdout/stderr plus two retained diagnostic files contained no canary or captured media; temporary files were removed. The local Vite fixture explicitly disables `.env` loading. A supplemental attempt to type-check runner/test files could not resolve Node type definitions, which are not installed; the project type-check covers `src` and passes. No dependency was installed. None of these checks executes the mapped test against a connected environment.

Keep the canonical row's implementation `implemented_pending_connected_verification`, E2E `unverified`, and human manual QA `not_started`. On 2026-11-07 the user deferred connected verification and asked to continue. The approved [`auth.callback.success` workflow is locally implemented with both adversarial-review findings fixed](auth.callback.success.md), with connected verification unverified. This sequencing change does not authorize live Auth0 access or mark either behavior connected-verified.

## Run the credential-free implementation locally

```sh
node node_modules/vite/bin/vite.js --config tests/browser/vite.config.ts
```

[Open the local implementation](http://127.0.0.1:5185/). Its fictitious domain is not an Auth0 account. Use `pnpm test:browser` to exercise the redirect boundary with interception; the browser display server alone does not intercept a clicked redirect.
