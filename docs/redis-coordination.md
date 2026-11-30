# Redis coordination failure policy

The existing `production_like_environment()` policy covers `prod`, `production`, `prod-next`, `stage`, and `staging`.
Readiness requires a responsive Redis in those environments. Runtime admission also enforces the policy, so an outage
after readiness cannot silently convert shared controls into independent per-process limits.

- SSE admission requires shared fleet, tenant, and user capacity. Missing or failed Redis rejects with HTTP 503 and
  `Retry-After: 1`, returning the local permit. Redis admission and cleanup are separately bounded to one second.
- Expensive-route rate limiting rejects missing or failed Redis with HTTP 503, code `request_rate_limit_unavailable`,
  and `Retry-After: 1`. Redis increment plus expiry are bounded to one second. Successful coordination retains the
  existing HTTP 429 limit response. Other routes are unaffected.
- Tool capacity rejects missing production Redis before starting the operation. Configured Redis failures never use
  local capacity in any environment. A lost active tool lease retains the existing partial-effect error contract.
- Detached-run subscriber presence cannot be reconstructed from a different worker's local map. Missing configured or
  production Redis returns unknown presence, interpreted as possibly watched. Attach fails instead of issuing a local
  token. Count reads and attach writes are bounded to one second. Progress keeps its existing owning-worker floor.
  An outage therefore suppresses idle cancellation; the independent hard ceiling still bounds the run.

Non-production environments preserve explicit single-worker operation without Redis. SSE falls back to its local
semaphore; expensive-route rate checks remain best effort; tool capacity and detached-run presence use local state only
when Redis is not configured. These local modes do not provide cross-worker coordination. `dev-next` remains outside
the production-like set, as defined by the existing environment policy.
