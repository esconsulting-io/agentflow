# Complete the sign-in callback

**Preview v1 approved; implemented locally with review fixes; connected verification unverified.** Behavior `auth.callback.success`, parent `AUTH-01`, mapped test `e2e/auth.callback.success`. The [inventory](../behaviors.json) is canonical: definition `reviewed`, preview/approval `approved`, implementation `implemented_pending_connected_verification`, E2E `unverified`, manual QA `not_started`.

On 2026-11-07 the user selected option **1**, approving this callback scope and proceeding to the Acorn Vue preview. That decision approves the definition, not the new preview or implementation.

The user subsequently approved the concrete preview v1 with “this looks good - what is next?” and explicitly requested implementation with “please do that.” The [dedicated implementation Goal](codex://threads/01a1b8ea-c4cb-7711-84ce-3098ad5ca2bd) covers local implementation, credential-free verification, and the mapped connected-test definition. Live Auth0 execution remains deferred and outside that Goal's authorization.

## Reviewed behavior

When the browser returns to the configured callback route after a sign-in started in this tab, the app finishes the SDK-owned transaction once. On success, it establishes the in-memory authenticated session and replaces the callback URL with the safe application destination. The user sees signed-in confirmation. Customer data and administration controls stay gated until authoritative workspace/tenant resolution succeeds in a separate workflow.

The only implemented return route is `/`. Preserve its original query and fragment, such as `/?view=all#settings`. Missing or malformed return state, external/network paths, ambiguous input, auth/API paths, and unimplemented routes fall back to `/`. Use the destination returned in SDK app state, not a new destination supplied in the callback query. Replacing browser history removes the callback URL; do not merge its response parameters into the destination.

The initial candidate row required a tenant claim accepted by Core. The reviewed definition separates that server authorization outcome from successful SDK callback processing. It retains the requirement to verify identity, tenant membership, roles, and any organization mapping before customer workspace access.

## Starting conditions and ownership

- The shared environment Auth0 domain, public SPA client, Core API audience/scopes, and callback are configured, and the SDK has the matching transaction created by sign-in initiation.
- The shared SPA client owns PKCE, transaction validation, code exchange, token validation, and its `localStorage` token cache. The app coordinates initialization, validates the known return route, replaces history, and presents the resulting state. Concurrent initialization must share the same callback operation.
- Success requires the callback to resolve, `isAuthenticated()` to be true, and a user profile to exist. Merely finding `code` in the URL or receiving an SDK return object is insufficient.
- No tenant/product/scope selection or admin role is required to finish authentication. A user profile and a constructed Core SDK client do not prove workspace authorization.
- The app does not store tokens/profile itself or put credentials, callback material, or provider error details into logs, screenshots, or browser storage. The SDK continues to own its temporary login transaction.

## User path and acceptance

1. On the exact configured callback route, show **Finishing sign-in…** with an accessible status. Keep protected navigation/data and repeat sign-in actions unavailable while processing.
2. Complete the SDK callback before ordinary session navigation. Simultaneous initialization must not submit the one-use code twice.
3. On validated success, replace browser history with the supported destination from SDK app state. Show **You're signed in** in the app's existing customer-neutral entry layout. Move focus to the result heading and announce the result without exposing callback data.
4. Keep the signed-in confirmation separate from workspace permission. This slice does not show agents, tenant/product/scope selections, admin controls, or a promise that customer access has been granted. Future workspace resolution replaces this confirmation once authorized context is available.

No artificial delay or extra Continue click is required in the live path. The pending view is visible only while work is actually in progress. There is no callback-triggered Core mutation and no persistence/read-back claim for this row. Reload restoration, renewal, sign-out, and callback rejection have their own Behavior IDs. Callback rejection must fail closed and use generic copy, but its detailed recovery interaction belongs to `auth.callback.error` review rather than this success row.

## Combination coverage

The inventory's return-destination classes all produce the same signed-in outcome. The mapped E2E definition will include data-driven root and root-with-query/fragment cases through real hosted login and callback. Focused unit cases cover the finite normalization/fallback classes: normalized root, absent/malformed state, absolute/network paths, backslash/control ambiguity, auth/API paths, and unimplemented routes. A controlled local browser boundary can cover duplicate initialization and fail-closed SDK results without presenting those as connected evidence.

Return-state/PKCE transaction data must not be forged or extracted to drive a connected case. Any invalid-return class that cannot be reached through the current user entry point remains a unit/local boundary check, with that coverage limit recorded. Browser Back/reload after completion belongs to restoration or callback-replay/error handling, not a repeated successful code exchange.

Both customer identities must eventually be exercised through the same environment to verify the broader shared-deployment model. This callback row alone does not establish Core token acceptance, tenant membership, two-customer data isolation, privacy-restricted restoration, or refresh-token rotation.

## Acorn Vue preview v1

[Open the running preview](http://127.0.0.1:5186/). [Preview source](../previews/auth.callback.success/CallbackPreview.vue), [pending screenshot](../previews/auth.callback.success/preview-v1-pending.jpg), [signed-in screenshot](../previews/auth.callback.success/preview-v1-complete.jpg), and [narrow screenshot](../previews/auth.callback.success/preview-v1-mobile.jpg).

The preview reuses the approved sign-in layout and installed Acorn Vue `AcornBadge`, `AcornButton`, and `AcornLoadingIndicator`. It starts at **Finishing sign-in…**. Use **Simulate success** to show **You're signed in** and focus the result heading. **Restart** returns to the pending state and focuses the simulation action. The product card has no extra Continue action or customer-data navigation. Its signed-in note says workspace access still needs confirmation.

Twelve selectable return-path fixtures cover root, root with query/fragment, normalized root, absent/malformed destinations, external/network paths, backslash/control ambiguity, callback/API paths, and an unimplemented route. The preview calls the existing `safeReturnTo` guard. Review controls display the requested/safe destination and simulated location outside the product surface. The browser's address stays local; this readout demonstrates the history result without pretending a callback happened.

There are no Auth0 clients, callback exchanges, real profiles, tokens, transaction values, runtime-config reads, or Core calls. The pending state is held for review until **Simulate success**; it adds no delay requirement to the live workflow. Acorn's loading graphic is decorative; the pending text owns the status, and focus on the completion heading conveys the result. Actual assistive-technology speech remains unverified. The project Acorn extension remains an empty scaffold; the installed Acorn base design guidance and binding contracts informed this composition.

Run locally with Node 22.23.4 or another supported version:

```sh
node node_modules/vite/bin/vite.js --config docs/previews/auth.callback.success/vite.config.ts
```

The preview config disables environment-file loading and does not load Wrangler or runtime values. Preview v1 is approved, and its pending/signed-in product surface is now implemented separately in the actual app.

## Local implementation

- [App.vue](../../src/App.vue) captures a callback-like response in memory and clears its non-root URL before configuration/network work. It processes only the configured callback route after validating live configuration, then replaces history with the safe returned destination and displays the result. Root application query keys are preserved. Configuration or callback failure cannot render signed-in confirmation; user-facing copy stays generic.
- [auth-callback.ts](../../src/lib/auth-callback.ts) coordinates one callback operation per shared client/document. Concurrent calls share the promise; completed success/failure is retained to prevent replay of the consumed code. Wrong-origin/route, incomplete/duplicate code-state, disabled configuration, and legacy token responses fail closed. SDK success must be followed by authenticated state and a profile with a usable subject. The returned result contains only a status and safe destination, never profile/token/provider diagnostics.
- [auth.ts](../../src/lib/auth.ts) connects the coordinator to the existing shared client. The old callback branch was removed from the unwired `restoreWorkspace` scaffold so there is one callback owner. That scaffold's profile-plus-constructed-SDK-client result remains insufficient for authoritative workspace access and is not invoked by this path.
- [auth-session.ts](../../src/lib/auth-session.ts) already owns the shared memory-cached client and supported return-route validation; reuse those contracts.
- [CallbackView.vue](../../src/components/CallbackView.vue) implements the approved Acorn pending/signed-in card, pending status, and completion-heading focus. It contains no review controls, extra Continue action, customer data, protected navigation, or profile presentation.

The failure support used by this success slice cleans the response URL and offers the existing sign-in action with a generic error. It does not approve or complete the separate `auth.callback.error` recovery workflow. Restoration, renewal, authoritative tenant resolution, backend isolation, and sign-out remain separate.

### Source context

- Static inspection of the existing admin app's `src/router/views/login.vue` and `src/utils/authRedirects.js` confirms callback handling followed by sanitized navigation. Its legacy implicit/direct-token compatibility and application-specific onboarding are not requirements for this app.
- The installed Auth0 SPA SDK 2.29.0 `src/Auth0Client.ts` implements `handleRedirectCallback`, delegates to the login callback handler, consumes its transaction, exchanges the code, and returns stored app state. [Official callback API](https://auth0.github.io/auth0-spa-js/classes/Auth0Client.html#handleRedirectCallback) and [SPA SDK guidance](https://auth0.com/docs/libraries/auth0-single-page-app-sdk) support SDK ownership. Deployed settings and successful callbacks remain unverified.

## Verification evidence

On 2026-11-07, the preview's `vue-tsc` check and Vite production build passed. A local Chromium check exercised all 12 return-path fixtures, both visible states, keyboard activation, completion/restart focus, the absence of product actions, and the simulated location readout. Desktop (1440 × 960) and narrow (390 × 844) screenshots were rendered and inspected, with no horizontal overflow at the narrow width. No page errors, external requests, runtime-config reads, or API requests were observed. These are prototype checks, not callback/session/tenant verification. No product code or dependency changed, and product suites were not rerun for this isolated preview.

### Local implementation checks (2026-11-07)

| Check | Result and boundary |
| --- | --- |
| Regression reproduction | The new production browser callback test failed on the unwired app, then passed after callback integration. |
| Node 22.23.4, `node --experimental-strip-types --test tests/*.test.ts` | 48 tests pass. Five callback tests cover shared-client/single-flight behavior, no consumed-code replay, required authenticated state/profile, sanitized failure, safe app state/custom callback route, and invalid input guards. A new runner test prevents hosted-login-only authorization from enabling code exchange. |
| `playwright test --config playwright.local.config.ts` | 9 tests pass: the previous 3 plus 6 callback checks. The real app and SDK complete a redirect/transaction/code-exchange path against an intercepted fictitious issuer with synthetic token responses. Root/query/fragment returns, pending and completion focus, nonce rejection, missing transactions/legacy responses, configuration failure, root query preservation, and the absence of Core data requests are checked. These synthetic responses do not establish issuer identity, signature verification, or live Auth0 success. |
| `vue-tsc -p tsconfig.json --noEmit` | Pass. |
| Frontend build | Pass using `vite build --config tests/browser/vite.config.ts --outDir /tmp/agentflow-callback-implementation-v1`. No environment files/real configuration loaded; bundle-size advisory remains. Full Worker build/deployment not run. |
| Production visual checks | Desktop 1440 × 960 and narrow 390 × 844 screens inspected. [Pending](../previews/auth.callback.success/implementation-v1-pending.jpg), [signed-in](../previews/auth.callback.success/implementation-v1-complete.jpg), and [narrow](../previews/auth.callback.success/implementation-v1-mobile.jpg) screenshots use local protocol fixtures, with no review controls or horizontal overflow. Human manual QA/screen-reader speech remain unverified. |
| Connected discovery and guards | Exactly two mapped definitions are discovered: sign-in initiation and callback success. Each command's selection resolves to exactly its own definition. Discovery/preflight perform no connected run. |
| Diagnostic safety | A forced synthetic browser failure reached its test error; stdout/stderr and two retained diagnostic files contained no callback canary or captured media. Temporary files were removed. |

The real frontend is available locally at [127.0.0.1:5185](http://127.0.0.1:5185/), using explicit fictitious settings. It does not simulate a successful callback when opened normally; use `pnpm test:browser` for the intercepted local protocol checks. The separate preview at port 5186 remains a visual simulation. No real user/profile/session was inspected, no credentials used, no live Auth0 contacted, and no deployment/account/membership/permissions changed. Existing local package links remain in use; no clean published-package install or CI pass is claimed. The project type-check covers `src`; standalone runner/test type-checking still lacks Node type definitions as previously recorded.

Initial source/spec self-review reported no unresolved findings at that checkpoint. A later requested adversarial review reproduced two issues: callback parameters reached asset requests through Referer before Vue cleanup, and the connected test's protected-request observer missed startup requests. The [review record](../../PROJECT_PLAN.md#adversarial-review-of-current-auth-work-2026-11-07) retains the reproduction evidence. The user then explicitly requested both fixes; the regressions and resolution below restore implementation `implemented_pending_connected_verification`. Preview approval remains valid. Reviews ran sequentially in the main agent, not independently; no release readiness or connected pass is claimed.

### Review fixes and regressions (2026-11-07)

Both reported findings are fixed locally:

- [index.html](../../index.html) declares `no-referrer` immediately after the charset, before app resources. The production-build regression in [auth-security.spec.ts](../../tests/browser/auth-security.spec.ts) builds the real frontend with the credential-free Vite config, serves it on an ephemeral loopback server, and records received asset headers. A synthetic callback navigation loads actual JS/CSS and subsequently cleans the URL, with **zero callback-canary Referer disclosures**. Temporary build/server resources are removed. This checks asset request headers, not deployed host access-log handling of the initial callback URL.
- [callback-entry.ts](../../tests/e2e/callback-entry.ts) installs request/response observation before creating or navigating a page. It retains only same-origin API pathnames, never callback queries, and filters them against the runtime proxy prefix once configuration is validated. The mapped [callback definition](../../tests/e2e/auth.callback.success.spec.ts) uses this helper and checks for forbidden requests both before sign-in and after callback. The local regression injects a protected request before runtime configuration resolves and verifies that the same helper detects it. Existing local root/query-fragment success tests also use this helper, exercising normal startup without a false positive and subsequent SDK token-response observation.

The two regressions first failed with the reported behavior and pass after the fixes. All **48 Node tests**, **11 local browser tests**, and the project Vue type check pass; the browser regression also performs a successful production frontend build. Discovery still finds exactly the same two mapped definitions without executing them. No dependency, UI design, Behavior ID, E2E mapping, credentials, live configuration, account, permissions, or deployment changed. Both review findings are closed locally; connected execution, full Worker/deployment verification, tenant authorization/isolation, and human manual QA remain deferred or unverified. See the [fix record](../../PROJECT_PLAN.md#adversarial-review-fixes-2026-11-07).

## Deferred connected callback run

The stable mapping is defined in [auth.callback.success.spec.ts](../../tests/e2e/auth.callback.success.spec.ts), never executed. It exercises root and root-with-query/fragment through a fresh visible browser context per case, real hosted login and code exchange, then checks signed-in confirmation/focus, exact cleaned return URL, a successful token endpoint status without reading its body, and no protected Core request. It supplies no credentials, extracts no SDK transaction, uses no interception, and exports no authenticated state. An authorized operator must complete hosted login in each fresh context within the bounded wait; unattended CI authentication remains unresolved.

Execution requires the [approved non-production public configuration](auth.signin.start.md#connected-verification-and-remaining-conditions) and explicit authorization for **callback processing/code exchange**, in addition to hosted-login access. Set `AGENTFLOW_E2E_ALLOW_CALLBACK=true` only after that separate authorization. Confirm an approved test identity and connection/identity-provider path and access to the visible browser. Do not discover credentials from local state or provision users/memberships/settings to satisfy the test.

```sh
# Syntax check only; needs the approved public values and explicit callback authorization flag.
pnpm test:e2e:callback --check

# Deferred: requires an authorized operator to complete both hosted logins.
pnpm test:e2e:callback
```

The guarded default `pnpm test:e2e` still selects sign-in initiation only; it cannot silently run callback exchange. `pnpm test:e2e --list` discovers both mappings without execution. Both commands retain restricted environments, fixed outcome/phase output, and disabled screenshots/traces/video/page snapshots/saved browser state. Missing prerequisites exit nonzero, never skipped-pass.

Connected callback success, a real issued identity, Core acceptance/tenant membership, two-customer isolation, restoration/renewal, and backend directory isolation remain unverified. The user's decision to defer connected verification does not convert local fixtures into a pass. Project findings and evidence are recorded in the [plan](../../PROJECT_PLAN.md#callback-implemented-locally-2026-11-07).
