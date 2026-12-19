# Sign in through any OpenID Connect provider

## Context

Core verifies tokens from any OpenID Connect issuer, but the app could sign users in only through Auth0. A principal ID
contains a provider label, the issuer and the subject, and the app had `auth0` fixed as the label.

## Decision

- `AUTH_PROVIDER=oidc` uses `openid-client`, a certified library the Auth0 SDK already installs. It handles discovery,
  PKCE, state, nonce and ID token checks. `oidc-client-ts` was rejected because it does not check the ID token's issuer
  or audience.
- `AUTH_PROVIDER=auth0` keeps the Auth0 SDK, its storage and its options, so existing sessions continue. Both clients
  implement `SignInClient`, and the rest of the app does not know which one is in use.
- The discovered issuer must equal `OIDC_ISSUER` character for character, as in Core. The library alone normalizes some
  differences.
- `OIDC_PROVIDER` is required and has no default. A guessed label would produce principal IDs that do not match Core's.
- The session is in `localStorage`, as with Auth0, because refresh tokens must survive a reload. The PKCE transaction is
  in `sessionStorage` and is removed before it is used.
- One tab renews at a time, under a Web Lock. A rotated refresh token used twice would revoke the session.
- `invalid_grant` ends the session. Other renewal failures keep it, so a network error does not sign the user out.
- Errors carry the OAuth error code only, never the provider's response. Logout sends the client ID instead of an ID
  token, so no token is in a URL; some providers then ask the user to confirm.
- `AUTH0_*` and `OIDC_*` together are refused, by presence and not by value, which is Core's rule. Every
  `AUTH0_*` name counts, but only the four known `OIDC_*` names, because Kubernetes adds variables such as `OIDC_PORT` for
  a Service called `oidc`.

## Consequences

Script running on the app origin could read the cached tokens, as described in
[Persist the Auth0 token cache](persist-the-auth0-token-cache.md). Organization links remain an Auth0 feature.

[OIDC client](../src/lib/oidc-client.ts) · [Client selection](../src/lib/auth-session.ts) · [Settings](../src/worker.ts)
