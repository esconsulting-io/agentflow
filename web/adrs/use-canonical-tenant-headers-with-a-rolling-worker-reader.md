# Use canonical tenant headers with a rolling Worker reader

## Decision

App transports emit `x-agentflow-tenant`. Tenant discovery removes both that name and
the published `snc-tenant` alias before reading memberships. Tenant-specific caches
and request guards capture the canonical selector.

Already-open browser builds can still send `snc-tenant`, so the Worker accepts either
selector during this rollout. If both are present, their values must match exactly.
The Worker validates the selected tenant and forwards only `x-agentflow-tenant`;
neither incoming selector enters the generic header forwarding list.

## Consequences

The backend alias and the Worker reader remain until older browser callers have
drained. This change does not alter principal or resource authorization, SDK
versions, backend package pins, or deployment targets.
