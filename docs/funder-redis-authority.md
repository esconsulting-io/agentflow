# One-funder Redis authority

`framework/budget/funder_authority.py` implements the bounded atomic funder engine.
It is not wired into provider dispatch or application readiness. Importing this
module does not activate enforcement. Existing admission behavior is unchanged.

## Contract

- One environment, tenant shard, funder subject, UTC month and active generation
  identify authority. A policy digest and exact cap fence every operation.
- Money uses integer units of USD 0.00000001. Values outside the exact Lua integer
  range (maximum USD 90071992.54740991) or requiring rounding are rejected.
- Reserve checks settled plus reserved plus the proposed ceiling atomically.
  At most 10,000 active attempts are permitted per funder/month.
- `applied` and `existing` distinguish initial application from replay. Neither
  replaces durable dispatch ownership: an existing reservation must never cause
  a second provider call.
- Settle consumes a committed exact **budget charge**, not necessarily provider
  cost. It releases that attempt's reservation and records the charge once.
  An actual charge above the ceiling is retained and blocks further capacity
  where appropriate; already-spent money cannot be discarded to preserve a cap.
- Release requires committed known-no-spend evidence. Timeout, age and missing
  usage are not proof of no spend. Unknown outcomes retain their exposure.
- Correction is a low-level ordered replacement of an attempt's effective
  budget charge. Its event receipt makes retries idempotent. The delivery adapter
  must derive the absolute corrected amount and predecessor from committed
  settlement and append-only adjustments, using captured prices. This module
  does not read `LlmUsageAdjustment`, assign correction ordering, or persist a
  new durable correction schema. That adapter remains unimplemented.
- Original settlement retries after corrections acknowledge the original
  terminal receipt without reverting the corrected charge.

## Bounded I/O and failure behavior

Each Lua execution touches at most three same-slot keys, with no scans, loops,
SQL, pricing lookup or provider I/O. A shared pool bounds connections (default
16, configurable 1..64), waits and socket timeouts. Construct one authority per
application lifespan, not per request. Script registration/loading is reused.

The connection factory checks connectivity, script loading and an explicitly
supported eviction policy: `noeviction` or `volatile-lru`.
It reads `maxmemory_policy` from `INFO memory`, not the administrative `CONFIG`
command blocked by managed Redis services. Missing, unreadable, all-keys or other
unsupported policies block startup before script loading; there is no configuration
override or assume-safe fallback. Permit `INFO` for the runtime Redis principal.

`volatile-lru` can evict TTL-bearing cache keys, but authority, attempt, correction
and rebuild keys have **no TTL**. They are not eviction candidates. Do not add TTLs
to financial keys to relieve pressure. Redis OOM remains unavailable, never an
admission grant or zero balance; immutable delivery events remain queued for retry.
The engine checks persistent state and receipts on each operation. See Redis's
[eviction rules](https://redis.io/docs/latest/develop/reference/eviction/) and
[Lua OOM behavior](https://redis.io/docs/latest/develop/programmability/eval-intro/).

This removes a policy-change prerequisite for the existing `volatile-lru` target;
it does not add memory capacity, guarantee availability when full, or make legacy
TTL-bearing reservations safe. The policy must remain supported for the lifetime
of the connection. Hosted topology, capacity and failover certification remain
separate. Connectivity alone is insufficient: activation must also read and
validate the expected funder fence.

Missing, expiring, corrupt or mismatched state is unavailable, never zero spend.
Connection failure or a lost reply is uncertain: retry the same durable identity,
not a new reservation. Proven capacity exhaustion is a distinct denial.

Keys never expire automatically. Receipts and uncertain reservations require a
durable replay cutoff before retirement. The recovery worker now retires funder receipt keys in bounded pages after a
closed month has a fresh ledger reconstruction and no unresolved attempts.
Aggregate state and recovery guards remain persistent. See
[funder recovery](operations/funder-recovery.md#closed-month-receipt-retention).
User-month and run projection attempt fields are compacted by existing baseline
publication after certified closed-month retirement. Persistent member/run
aggregates and immutable SQL evidence retain their existing lifecycle and capacity
plan.

## Recovery and dispatch

Privileged enrollment/rebuild, fencing, durable outcome and adjustment delivery,
retries, receipt retirement and crash recovery are described in
[funder recovery](operations/funder-recovery.md). Paid dispatch requires the
modern binding and retained opening-ledger contract; missing financial state
never initializes new headroom.
Application readiness must incorporate authority checks before activation. The
managed-Redis compatibility change does not activate chat, drain outboxes, sweep
legacy keys, change deployment infrastructure or rewrite historical accounting.
Its accompanying no-op Alembic merge joins recovery and maintenance reconciliation
heads without changing either deployed migration.

Before chat enforcement QA, compose those integrations and prove a denied request
never dispatches, successful settlement updates the correct funder, Redis loss
blocks admission, and worker recovery preserves unknown exposure without creating
estimated charges. Engine tests alone do not establish these properties.

## Engine tests

On a disposable Redis configured with `noeviction` or `volatile-lru`, set `BUDGET_TEST_REDIS_URL`
and run these two test files with the repository's Python environment:

```sh
python -m pytest tests/integration/test_funder_redis_authority.py tests/unit/framework/test_funder_authority_contract.py --no-cov -q -s
```

Fixtures initialize only random test-tenant namespaces and delete only those
keys afterward. They do not flush databases, flush scripts or change the configured
Redis server's policy/memory limits. The memory-pressure fixture requires Docker
and creates its own loopback-only `redis:7` containers, one per supported policy.
Only those isolated servers have their memory limits changed; containers are
removed afterward. It proves cache eviction preserves financial hashes, OOM leaves
all four write operations unchanged, and same-identity retries apply exactly once.
The restricted-command test creates and removes one random ACL
user with `CONFIG` forbidden, so the disposable test Redis must allow ACL user
management. Initialization in a test fixture is not an operator rebuild path.

Coverage includes 500 concurrent contenders, replay/digest conflicts, settlement
and correction ordering, unknown exposure, lost replies, generation changes,
exact-money overflow, same-slot isolation, script reload and pool exhaustion.
Local latency output includes pool wait, not provider, PostgreSQL or network
deployment latency. Redis Cluster and failover need separate topology testing.
