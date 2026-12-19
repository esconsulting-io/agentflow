# Use canonical tenant headers

## Decision

App transports emit only `x-agentflow-tenant`. Tenant discovery removes that name
before reading memberships. Tenant-specific caches and request guards capture the
canonical selector.

The Worker validates the selected tenant and forwards only `x-agentflow-tenant`. It
builds upstream headers from an allowlist, so `snc-tenant`, `snc-userid` and any other
identity header a caller sends never reach Core. The earlier Worker also read
`snc-tenant` for browser builds that were open during that rollout. Those builds
belong to the old site, so this app no longer reads it.

The local development proxy forwards browser headers to Core directly. It strips
`snc-tenant` and `snc-userid` because Core still reads both aliases.

## Consequences

Remove the two names from the development proxy in `vite.config.ts` when Core stops
reading them (ES-1136). This change does not alter principal or resource
authorization, SDK versions or deployment targets.
