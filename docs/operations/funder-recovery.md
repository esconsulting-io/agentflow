# One-funder recovery (ES-270)

This is recovery infrastructure, **not paid-surface activation**. ES-271 must enroll
attempts before admission, consume the exact generation returned by recovery, and
prove dispatch gating. Deploying this change neither initializes Redis balances nor
changes which authority admits ordinary chat. Never invoke initialization/rebuild
implicitly during deploy, application startup, or a missing-key read.

## Safety contract

- A committed settled/rejected transition and its budget delivery intent share one
  PostgreSQL transaction. Only explicitly enrolled attempts produce new intents.
- Delivery uses captured exact USD budget amounts, currently at par with execution
  charges. Signed ledger adjustments create ordered absolute corrected amounts;
  no current rate card, reporting aggregate, or historical repricing is consulted.
- Unknown outcomes retain the entire captured reservation. Five-minute dispatch
  age only marks an enrolled dispatchable attempt unknown. It is never proof of
  no spend. Pre-dispatch evidence also remains held until an explicit outcome.
- Legacy stale-dispatch outbox jobs now park uncertain/missing evidence instead of
  inventing estimated-ceiling ledger charges. Only durable terminal evidence can
  authorize the legacy release; enrolled attempts use the new lane. Existing
  historical charges are not repaired. Do not drain a mixed outbox to test this.
- Missing/corrupt Redis state fails closed. Rebuild closes enrollment, captures a
  durable cutoff under a scope lock, replays bounded pages into a fresh UUID
  generation, verifies a checksum and totals, certifies through PostgreSQL CAS,
  and only then opens Redis admission. Outcomes after the cutoff deliver afterward.
- A completed-run resume only retries opening; it cannot republish an older
  snapshot over newer charges. Old-generation calls are refused.

## Schema and access

Migration `0220_funder_recovery` adds four tenant-local SQL-owned tables:
`funder_authorities`, `funder_attempt_bindings`, `funder_delivery_events`, and
`funder_rebuild_runs`. Foreign keys link enrollment to retained attempts and
delivery to terminal evidence or signed adjustments. Financial intent fields and
completed audit totals are immutable. Mutable fields are delivery/checkpoint
metadata, not a second usage ledger.

DDL has a 5-second lock timeout and 30-second statement timeout. It does not scan
or rewrite historical usage. Apply schema before starting the new code. Roll back
application code while preserving the additive tables; `downgrade()` deliberately
does not erase financial replay identities. Do not downgrade/re-upgrade the
Alembic stamp over preserved tables as a rollback procedure.

Rebuild, initialize, resume, and retirement require the PostgreSQL session login
to be a member of `agentflow_budget_recovery`. Provision that NOLOGIN role and
grant membership only to a dedicated operator login through approved infrastructure
administration. Do not grant it to the normal web/worker login. The operator also
needs ordinary tenant schema/table/sequence permissions and the target Redis
connection. The migration does not create roles or grant memberships.

## Background lane

`WORKER_MODE=worker/both` with `REDIS_URL` starts a separate recovery poller.
`funder_reservation_recovery` and `funder_settlement_delivery` have separate
one-minute scheduled definitions. The general scheduler excludes them; the new
lane excludes reporting and provider-calling handlers. `web` mode starts neither.
No generic persistence-outbox drain occurs here.

Per worker replica: at most two concurrent tenant polls and two Redis connections.
Each tenant poll has a 50-second timeout. Each handler claims at most 100 rows.
Delivery starts no new Redis command after its 20-second I/O budget; a command
already running is bounded by the client's 3-second timeout. Event claims last
30 seconds, failures retry with 5-to-300-second exponential backoff. A poll failure
does not discard financial evidence. Empty enrollment is a no-op, not initialization.

Database work: delivery has two short transactions and four SQL statements total
(claim + acknowledgement + two local timeout configurations), independent of
whether there is one event or 100. Recovery has one bounded CTE. Rebuild performs
one keyset SELECT and one checkpoint UPDATE per page, not per attempt; each page
has at most 100 attempts. No database connection is held across Redis or provider
I/O. Self-owned recovery transactions use 10-second statement / 2-second lock
timeouts. Rebuild/retirement never use Redis SCAN, FLUSH, or financial TTLs.

## Operator commands (one tenant/funder/month at a time)

Use the deployed extension-aware configuration and an explicitly verified target.
Do not paste credentials into commands, logs, or tickets. The script reads the
normal database and Redis settings. Always inspect the tenant, environment,
canonical 64-hex subject key, month, and cap before mutating.

```sh
# Bounded ordinary recovery/delivery; no role escalation, no provider calls.
python scripts/recover_funder_authority.py recover --tenant TENANT --limit 100
python scripts/recover_funder_authority.py deliver --tenant TENANT --limit 100

# Privileged rebuild of an existing enrolled authority; no policy/cap changes.
python scripts/recover_funder_authority.py rebuild --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --actor OPERATOR --reason INCIDENT

# Exit 2 means checkpointed and CLOSED; reuse the reported resume_run_id.
python scripts/recover_funder_authority.py resume --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --run-id RUN_UUID \
  --actor OPERATOR --reason INCIDENT

# After replacement is certified and its operator lease expires, repeat bounded
# retirement pages until retired=true. Only superseded generation keys are removed.
python scripts/recover_funder_authority.py retire --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --run-id RUN_UUID \
  --actor OPERATOR --reason INCIDENT --limit 100
```

Initial provisioning additionally requires `initialize`, `--environment`,
`--policy-digest`, and `--cap`. It refuses a funder/month with historical retained
attempts or positive ledger spend. **It is not a legacy backfill tool.** ES-271's
activation/cutover must explicitly handle existing-month history and in-flight
legacy writers, or choose a certified clean period. Never bypass this refusal or
seed an existing paid month at zero. Do not initialize an already active generation.

A rebuild invocation processes at most 100 pages (10,000 attempts), checkpoints,
and returns closed if more work remains. Resume within the same 10-minute operator
lease. PostgreSQL, Redis, and operator clocks must agree within two seconds.
After the lease expires, start a new rebuild with a new generation; do not edit
lease timestamps in a real tenant. Large-history rebuild duration needs the hosted
scale certification before activation. Failed commands leave evidence intact and
may leave authority closed; inspect the run instead of interpreting an error as zero.

Retirement requires a completed replacement covered by the current authority's
replay cutoff and an expired operator lease. Older completed replacements remain
eligible after subsequent rebuilds. It deletes
at most 201 superseded Redis keys per page and acknowledges only cutoff-covered
delivery intents, removing them from the due index. Current-generation receipts,
unknown exposure, and durable audit remain. Closed-period retention/archival and
production-size replay limits must be certified before paid activation; this
operator does not promise constant storage across unlimited attempts/history.
After multiple consecutive abandoned rebuilds, older abandoned stage/receipt keys
can remain: this command retires only a completed run's immediate predecessor.
Safe abandoned-generation reclamation, closed-period archival, and representative
replay capacity are explicit ES-274 pre-activation gates, not completed here.

## Verification and alerts

Run read-only queries in the verified tenant database. Do not log credentials or
attempt payloads. Monitor status, oldest due intent, retry count, unknown exposure,
and expired incomplete rebuilds; a nonempty due backlog older than five minutes or
a closed authority requires investigation, not an automatic reset.

```sql
SELECT subject_key, period_start, status, generation, epoch, replay_cutoff, lease_until
FROM funder_authorities;

SELECT count(*) AS due, min(e.created_at) AS oldest, max(e.failures) AS retries
FROM funder_delivery_events e
JOIN funder_attempt_bindings b USING (attempt_id)
JOIN funder_authorities a USING (subject_key, period_start)
WHERE e.delivered_generation IS NULL AND e.sequence > a.replay_cutoff;

SELECT p.phase, count(*), sum(b.ceiling_usd) AS captured_exposure
FROM provider_attempt_evidence p JOIN funder_attempt_bindings b USING (attempt_id)
WHERE p.phase IN ('pre_dispatch','dispatchable','unknown') GROUP BY p.phase;

SELECT run_id, generation, epoch, event_cutoff, enrollment_cutoff, checkpoint_cursor,
       completed_at, checksum, settled_usd, reserved_usd, active_attempts, retired_at
FROM funder_rebuild_runs ORDER BY started_at DESC LIMIT 20;
```

For QA, use disposable PostgreSQL and real `noeviction` or `volatile-lru` Redis, not the user's existing
mixed outbox/leases. Run `tests/integration/test_funder_recovery.py` plus durable
attempt, authority, scheduler, and legacy dispatch regressions. Fault-injection tests
simulate time only in random disposable schemas. No provider credentials/calls or
new chats are needed to test this inactive engine. ES-271 owns denied-chat proof;
ES-265/ES-274 own hosted mixed-load, recovery-window and exact-composition evidence.

Managed Redis readiness uses `INFO memory` (not `CONFIG`) and accepts only those
two tested policies. Financial keys must remain persistent; TTL-bearing legacy
reservations are not protected by this contract. OOM is an unavailable authority,
not spare capacity: preserve delivery intents and retry the same evidence after
capacity recovers. See [the authority contract](../funder-redis-authority.md) for
the isolated pressure test and ES-271 cutover boundary. Do not delete financial
keys, reset balances, or drain the mixed outbox to relieve memory pressure.
