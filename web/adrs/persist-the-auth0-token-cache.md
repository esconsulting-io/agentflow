# Persist the Auth0 token cache

## Context

The Auth0 client kept its tokens, including the rotating refresh token, only in page memory. Browsers discard background tabs to save memory, and a discarded tab reloads when the user returns. A reload, a new tab or a manual refresh lost the refresh token, so restoration fell back to Auth0's hidden-iframe session check.

That check needs the Auth0 session cookie on the Auth0 tenant domain, which is a third-party cookie from the app's origin. Chrome with third-party cookies restricted, Safari, Firefox and Brave block it, so users were sent back to sign-in after almost every period of inactivity. Where the cookie worked, the session still ended with Auth0's SSO session, not the refresh token (ES-1003).

## Decision

- Use the SDK's `localstorage` cache with `useRefreshTokens`. A reload restores the cached session and renews access tokens with the refresh token, without the iframe.
- Keep the iframe fallback for when the cache has no refresh token, such as after storage is cleared.
- Require refresh-token rotation with reuse detection on the Auth0 client. Use an inactivity lifetime of about 14 days and an absolute lifetime of about 30 days.
- Sign-out goes through the SDK `logout`, which clears the cache before redirecting.
- The app does not read or write tokens in storage itself. Core verifies the token and authorizes every workspace request.

## Consequences

Users stay signed in across reloads and sleeping tabs until the refresh token expires or is revoked. Script running on the app origin could read the cached tokens, so the origin must not load untrusted script. Rotation limits a stolen refresh token, because reuse revokes the token family. Signing out in one tab clears the cache for every tab on that origin.

[Auth0 client options](../src/lib/auth-session.ts) · [Session restoration](../src/lib/auth.ts)
