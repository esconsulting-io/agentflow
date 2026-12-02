# MCP agent run ownership and retention

`ask_agent` keeps its existing polling contract. Each API process has a fresh UUID owner identity; each newly
started run receives a 90-second database lease bound to that owner. Detached execution renews the lease every
15 seconds. Lease renewal and completion both compare the owner and require an unexpired lease. A stalled or
restarted process cannot renew an expired lease or replace the terminal outcome written by another replica.
A lost heartbeat stops local execution and reports uncertain completion; it does not authorize replaying
external side effects.

The existing per-tenant run reaper also sweeps MCP runs every minute, in batches of at most 500 rows with
`FOR UPDATE SKIP LOCKED`. It marks only expired leases failed. Identical calls reuse these uncertain failures;
a caller must deliberately use a new request identity after checking the conversation. Ordinary failures remain
retryable. Startup never marks every running row failed.

Completed and ordinary failed result rows expire after 30 days. An uncertain failure keeps only a compact
error and dedupe identity while its grant remains active: deleting that identity would silently permit an
identical retry to repeat side effects whose completion is unknown. After the grant is revoked, the same
30-day retention sweep removes its uncertain markers too. No answer or artifact payload is retained in an
uncertain marker.

Migration `0443_agent_mcp_run_leases` is additive. Existing runs and old workers inserting during a rolling
upgrade receive a 30-minute grace lease; the migration does not fail them. New workers use renewable short
leases. Stop updated workers before downgrading the schema. Rolling back execution code also rolls back the
uncertain-failure dedupe rule, so drain and disable MCP run exposure before such a rollback rather than allowing
an old worker to retry uncertain failures.

Regression coverage exercises owner isolation, expired-owner fencing, live replica preservation, explicit retry
identity, bounded retention, populated migration upgrade/downgrade, heartbeat cancellation, and refusal to report
a late success after the completion fence rejects its write. Maintenance emits `agent_mcp.runs.maintained`
counts; heartbeat/storage failures emit run identifiers without delegated credentials.
