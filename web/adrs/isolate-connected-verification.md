# Isolate connected verification from local fixture runs

## Context

Connected checks can encounter real authentication metadata, saved content or control actions. Local test output and pre-existing profiles are unsuitable for those checks.

## Decision

- Build local browser fixtures from credential-free config and an independent origin/cache. Launch connected sign-in with a small environment allowlist, a fresh browser context and no reused session. Preserve `HOME` for the browser binary cache. Observe pathnames before navigation without recording queries.
- Use a fixed-output reporter and disable Playwright failure captures, including the pinned runner's failure-prompt page snapshot. Browser checks establish the exact steps they observe. A successful authorize status alone cannot establish a redirect. A callback check establishes callback completion and requires a separate Core authority check for workspace access.
- Keep connected guard state and previously verified identities in process memory across same-process Vite reloads. Write only sanitized receipts. Limit controlled Skills mutations to owned, prefixed records. Connected Usage remains read-only, including its POST directory resolution read.
- In the Node proxy used for connected Usage, set duplex for streamed request bodies and reconcile response headers with Fetch-decoded bytes.
- Rebuild all TypeScript projects when packing unpublished Acorn snapshots so a previous compiler program cannot affect emitted declarations. Include linked Acorn checkouts in the Vite filesystem allowlist for their native SVG requests.

## Consequences

Local, connected and pinned-source checks can be rerun without borrowing an existing session or local mirror configuration. Runner upgrades require verifying that failure output still excludes page snapshots.

[Connected runner](../scripts/test-connected-signin.ts) · [Playwright follow-up](https://linear.app/synclyus/issue/ES-994/replace-or-verify-the-connected-playwright-snapshot-opt-out-on)
