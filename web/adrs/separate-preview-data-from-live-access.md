# Keep preview data behind an explicit route

## Context

The standalone app needs usable review data and repeatable tests without granting live data access or producing a false success for a failing real operation.

## Decision

- Create preview adapters only after an explicit validated preview response. Keep synthetic state in fixture or repository boundaries and make independent reads return snapshots. A profile, route, missing config or failed live operation cannot select preview data. Demo approval and method availability come from explicit preview fixtures.
- Keep review previews isolated from runtime configuration and credentials. Preserve browser link behavior for modified clicks.
- Preview Mentions assets that carry request parameters must remain real asset URLs so bundling cannot convert them to data URLs. A static Skills demo can use the local parser only for the known absent POST handler. A configured preview endpoint's failure is visible. Live module and package validation remains the server's responsibility.
- Run local browser tests against the real app, components and installed SDKs where integration matters. Replace external Auth0 and Core requests with explicit synthetic services. Reuse some saved IDs across fixture tenants so tests can detect cross-tenant state reuse. The auth-only scope fixture leaves ordinary catalog requests on their normal adapters.

## Consequences

Fixture coverage can establish app behavior and integration wiring. Connected acceptance requires a real authorized session and independent service evidence.

[App entry](../src/App.vue) · [Skills preview repository](../src/lib/demo-skills-repository.ts) · [Local browser fixtures](../tests/browser/sdk-workspace-fixture.ts)
