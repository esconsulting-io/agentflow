# Require verified workspace context before mounting live tools

## Context

An Auth0 profile, a route selection, and a token hint can help identify the intended workspace. Core owns the decision to admit the user to that workspace and authorize requests within it.

## Decision

- Capture and scrub the callback response before configuration or network work. Cache the exchange result for the life of the document, including failure, because authorization codes are single use. Restore cached Auth0 sessions with silent token acquisition and complete callback exchanges only through the callback handler.
- Mount live catalogs after Core verifies the requested directory context and its complete ancestry. Resolve Tools deep links before mounting their workspace. Retire old-scope UI, caches and pending operations before rendering a new accepted scope. Scope changes preserve unrelated URL filters and the fragment.
- Use a fresh scoped transport for each operation. Capture its bearer, verified tenant, authority epoch and scope or cancellation signal as applicable. A token claim may partition state only after Core accepts the same token. An expired or rejected token ends the operation, and a later deliberate action can acquire a new one.
- Tenant-wide resources keep catalog and storage identity independent of the selected leaf. Keep actor-specific authorization caches separate. A full-page MCP OAuth return has a fresh local authorization epoch, so use verified identity to reconcile the original context.

## Consequences

Silent restoration failure leaves sign-in available. Access checks precede live rendering and delayed work cannot write under a newly selected context. Preview routing uses its own explicit gate. Core still authorizes each resource request.

[App entry](../src/App.vue) · [Scoped transport](../src/lib/scoped-sdk.ts)
