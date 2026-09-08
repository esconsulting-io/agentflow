# One-funder Redis authority

`framework/budget/funder_authority.py` implements ES-269's bounded atomic engine.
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

The connection factory checks connectivity, script loading and `noeviction`.
It currently requires permission to read `CONFIG GET maxmemory-policy`; an ACL
that forbids that command blocks startup. Hosted topology/ACL compatibility is
not certified. Connectivity alone is insufficient: activation must also read
and validate the expected funder fence.

Missing, expiring, corrupt or mismatched state is unavailable, never zero spend.
Connection failure or a lost reply is uncertain: retry the same durable identity,
not a new reservation. Proven capacity exhaustion is a distinct denial.

Keys never expire automatically. Receipts and uncertain reservations require a
durable replay cutoff before retirement. Consequently total receipt storage
grows with attempts until ES-270 supplies generation retirement. Do not activate
this engine indefinitely without that lifecycle and a capacity plan.

## Activation dependencies (not implemented here)

ES-270 owns privileged audited initialization/rebuild, fencing, durable outcome
and adjustment delivery, retries, generation retirement, and crash recovery.
ES-271 owns paid-surface dispatch integration and rollout. Application readiness
must incorporate authority checks before activation. No worker, outbox drain,
legacy sweeper, migration, deployment workflow or historical rewrite is added.

Before chat enforcement QA, compose those integrations and prove a denied request
never dispatches, successful settlement updates the correct funder, Redis loss
blocks admission, and worker recovery preserves unknown exposure without creating
estimated charges. Engine tests alone do not establish these properties.

## Engine tests

On a disposable Redis configured with `noeviction`, set `BUDGET_TEST_REDIS_URL`
and run these two test files with the repository's Python environment:

```sh
python -m pytest tests/integration/test_funder_redis_authority.py tests/unit/framework/test_funder_authority_contract.py --no-cov -q -s
```

Fixtures initialize only random test-tenant namespaces and delete only those
keys afterward. They do not flush databases, flush scripts or change Redis
configuration. Initialization in a test fixture is not an operator rebuild path.

Coverage includes 500 concurrent contenders, replay/digest conflicts, settlement
and correction ordering, unknown exposure, lost replies, generation changes,
exact-money overflow, same-slot isolation, script reload and pool exhaustion.
Local latency output includes pool wait, not provider, PostgreSQL or network
deployment latency. Redis Cluster and failover need separate topology testing.
