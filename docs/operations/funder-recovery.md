# One-funder recovery

Every paid provider request requires a durable monthly authority and a granted Redis reservation. Missing policy, unknown accounting, unavailable Redis, or an exhausted cap keeps dispatch closed. Authority rebuild reconstructs state from retained evidence; it never makes provider calls, drains the mixed persistence outbox, deletes financial keys, changes a saved cap, or reprices a charge.

## Accounting and recovery states

Migration `0388_budget_opening_ledger` replaces the retired accounting lanes with an opening ledger. Old exposure treatments and rebuild checksum receipts remain immutable audit evidence; they cannot accept new treatments. Each historical usage event contributes once, including its retained adjustments and exact tenant/scope ownership. Historical reservations are not reconstructed from elapsed-time estimates. Existing historical provider attempts retain their explicit opening treatment. A late accepted receipt advances the authority's opening revision and closes admission until a fresh rebuild includes it.

```mermaid
stateDiagram-v2
    [*] --> Prepared: durable attempt and captured price ceiling
    Prepared --> Rejected: admission denied before dispatch
    Prepared --> Reserved: Redis grants reservation
    Reserved --> Dispatchable: durable dispatch gate
    Reserved --> Released: proven non-dispatch
    Dispatchable --> Charged: exact retained charge evidence
    Dispatchable --> Unknown: outcome cannot be established
    Unknown --> Charged: late exact receipt
    Unknown --> Released: proven zero charge
    Unknown --> Estimated: 24 hours without a receipt
    Estimated --> Adjusted: authoritative receipt and linked ledger adjustment
    Adjusted --> [*]
    Rejected --> [*]
    Released --> [*]
    Charged --> [*]
    note right of Unknown
        Retain exposure and block unsafe reuse.
        Timeout alone is not release evidence.
    end note
```

At 24 hours the worker settles unresolved modern attempts at the reserved ceiling with charge source `estimated_ceiling`. It retains the original estimate and appends the difference when a final receipt arrives. Repeated delivery of that receipt leaves the balance unchanged.

The separate OpenRouter unknown-hold poll can read the exact recorded generation using the original dispatch credential. `framework/billing/late_receipts.py` prices and records that later receipt through the canonical billing writer; it does not import the LLM service or send a new generation. The execution remains failed with its original unknown reason even when its charge becomes exact. The immutable ceiling event and exact settlement remain auditable, and repeated usage-outbox delivery inserts only one ledger row.

Rejected, released, and charged are terminal accounting outcomes. Unknown is unresolved, not a measured zero. Delivery of the same retained receipt is idempotent. Conflicting receipts fail rather than overwrite evidence. Historical opening receipts follow the opening-ledger contract and cannot be reclassified through an operator exposure command.

Recovery itself has a separate fenced lifecycle:

```mermaid
stateDiagram-v2
    [*] --> Absent
    Absent --> Rebuilding: verified enrollment
    Active --> Rebuilding: Redis loss or changed opening revision
    Rebuilding --> Rebuilding: bounded checkpoint and owned resume
    Rebuilding --> Active: durable checksum and Redis OPEN agree
    Rebuilding --> Closed: invalid ownership or unresolved evidence
    Closed --> Rebuilding: explicit verified repair
    Active --> Active: retire superseded generation keys
```

A checkpoint is closed, not successful completion. Recovery must verify the saved generation, policy digest, opening revision, checkpoint and live Redis state before reporting ready. Never reset or stamp a tenant to bypass a failed check.

## Read-only inventory

Use the deployed composition, its current database migrations and configured environment. Inventory targets one exact tenant, environment and UTC month; it creates no authority, policy, receipt, lease or role. It includes the canonical tenant funder and pages saved local authorities without scanning external accounts.

```sh
python scripts/recover_funder_authority.py inventory --tenant TENANT \
  --environment dev --period YYYY-MM-01 --limit 100

python scripts/recover_funder_authority.py inventory --tenant TENANT \
  --environment dev --period YYYY-MM-01 --limit 100 --cursor RETURNED_CURSOR
```

Use `--subject SUBJECT_KEY` instead of a cursor to inspect one funder. A cursor is bound to the same tenant, environment and month. Page size is 1..100. PostgreSQL reads are bounded and read-only; saved owner/policy reads are batched. Redis inspection has concurrency at most two and a three-second bound per read. SQL sessions close before Redis I/O.

JSON output contains `schema_version: 1`, exact `target`, per-context diagnostics, `coverage_gaps`, and `next_cursor`. Policy presence, durable authority state and live Redis readiness are distinct observations. Ready is not an admission token or a promise of headroom. Inventory exits 0 on a completed inspection even when a context is unready. Missing schema, access or valid binding exits nonzero; it cannot become a healthy empty inventory.

## Explicit repair

Repair requires the exact subject, actor and incident reason, existing `agentflow_budget_recovery` role membership, and a verified physical database binding. It re-resolves configured funding ownership and the current saved cap. An already compatible, live verified authority is a no-op. Only a genuinely absent registered policy may be initialized; inconsistent retained policy history is refused.

```sh
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --actor OPERATOR --reason INCIDENT

# A missing scoped authority needs a verified canonical context manifest.
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --context-file /secure/context.json --actor OPERATOR --reason INCIDENT

# Resume the reported run within its unexpired lease using the same actor.
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --run-id REPORTED_RUN_UUID --actor SAME_OPERATOR --reason INCIDENT
```

A context file is one bounded (32 KiB) JSON serialization of `BudgetContext`, not a credential or independent authorization. Use the extension's canonical context for the persisted scope path, including `funderSubject`, `policyTemplateId`, `overridePath`, and any allowance override scope, exact decimal amount and source version. The command re-resolves that path, verifies the saved owner and funding definition, and checks the owner again under enrollment/rebuild locks. A stored hash or display name cannot establish scope identity. Foreign, changed or unverifiable owners remain blocked.

Pending accounting is not drained or bypassed. Repair preserves ledger evidence, saved caps, run ownership, unknown exposure and generation fences. The automatic reconciler actor is reserved. Expired, foreign or conflicting runs require inspection and an explicit rebuild; do not edit leases to let a worker take over operator work.

Exit codes for inventory/repair are 0 for completed inspection or verified repair/no-op, 2 for a checkpointed closed run with `resume_run_id`, 3 for explicit refusal, and 4 for inaccessible target or failure. Argument errors also exit 2, before a run exists and without a resume ID. Failure output is bounded and redacted.

## Other retained operator commands

`rebuild` and `resume` operate on an existing monthly authority and preserve captured accounting. `resume` requires the exact `--run-id`. `retire` requires that run identifier and retires only the selected old generation after retained delivery/recovery dependencies allow it. All three require subject, period, actor and reason.

```sh
python scripts/recover_funder_authority.py rebuild --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --actor OPERATOR --reason INCIDENT
python scripts/recover_funder_authority.py resume --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --run-id RUN_UUID \
  --actor SAME_OPERATOR --reason INCIDENT
python scripts/recover_funder_authority.py retire --tenant TENANT \
  --subject SUBJECT_KEY --period YYYY-MM-01 --run-id RUN_UUID \
  --actor OPERATOR --reason INCIDENT
```

`deliver` retries retained financial delivery intents. `recover` classifies recoverable reservations from durable evidence. `worker` runs the financial recovery lane for the named tenant. These commands do not scan a tenant directory or run unrelated persistence workers.

```sh
python scripts/recover_funder_authority.py deliver --tenant TENANT --limit 100
python scripts/recover_funder_authority.py recover --tenant TENANT --limit 100
python scripts/recover_funder_authority.py worker --tenant TENANT
```

Monthly rollover remains worker-owned and uses current verified funding context. There is no operator activation, legacy cutover, exposure hold/exclusion, or live-writer override. Use normal enrollment or exact-target repair for an absent authority.

## Qualification, operations and rollback

Before migration 0388, drain usage deliveries with the installed pre-upgrade writer and resolve every pending charge or synthetic admission-failure receipt under that version's verified recovery procedure. The migration refuses pending usage deliveries. The new runtime does not archive or silently discard those older queue rows. Preserve the existing rejected-admission archive as immutable historical evidence.

Use disposable PostgreSQL and Redis for regression tests, without provider credentials or calls. Exercise populated opening-ledger migration, scoped repair, owner drift, pending accounting, lost Redis replies, checkpoint/resume ownership, late receipts and rollover. Local tests do not establish a hosted tenant's readiness or authorize a live repair.

Managed Redis readiness uses `INFO memory`. Financial keys must be persistent; only `noeviction` and `volatile-lru` are supported. OOM means unavailable authority, never spare capacity. Preserve delivery intents and retry the same evidence after capacity recovers. Do not clear keys, zero balances or drain the mixed outbox to relieve pressure.

Deployment, live repair approval and observed recovery are separate events. Retain the exact target, incident reason, inventory, run ID and verified completion. Migration 0388 retires legacy writers and removes their live accounting columns and cannot be rolled back by deploying a pre-migration application. Recover with a compatible application and preserve the opening ledger, policy history, receipts, recovery rows and Redis state. No destructive schema downgrade is part of this runbook.

## Closed-month receipt retention

Migration `0394_funder_receipt_retention` adds an operational cleanup cursor; it
never deletes provider evidence, bindings, delivery events, usage, adjustments,
opening cohorts or audited rebuild checkpoints. Aggregate state and recovery
guards retain no TTL. User-month/run projection attempt fields are compacted by their existing
baseline publication before the cleanup checkpoint finishes;
member aggregate balances remain persistent.

The existing financial worker checks one scope per poll. A month becomes eligible
30 days after its end, only when every bound attempt is settled or rejected.
Unknown/prepared/dispatched attempts and active holds prevent closure. A current
completed rebuild, no older than 15 minutes, must certify the exact generation,
opening revision, settled charge and zero holds, with no post-cutoff bindings or
outcomes. Otherwise the worker requests ordinary bounded reconstruction first.

Closure increments the SQL and Redis recovery epoch, retains a permanent blocked
marker and checkpoints at most 100 attempt IDs plus 100 delivery IDs per page.
Only captured generation UUIDs are removed; a current active unblocked generation
is never deleted. Lost deletion replies replay the same page. Missing/corrupt
Redis schedules reconstruction from the retained ledger, rather than assuming
zero spend. This cleanup uses no Redis SCAN or financial-key expiration.

New readers can inspect the retained aggregate. Direct mutations against a
compacted period raise `RetiredAuthority` (an `AuthorityUnavailable` subtype);
terminal duplicates replay through durable evidence without charging again.
Late bound receipts/corrections are committed first, then reopen this protocol's
retired scopes on the next worker poll. The following ordinary reconciliation
rebuilds their exact charge into a new generation. Opening receipt/adjustment
invalidation reopens immediately with its revision fence. Neither path reopens
an independently/manual retired scope.

Apply the migration before the worker code. Older workers fail closed on the
blocked historical aggregate and do not perform cleanup. Current-period admission
is unchanged. After rollback, late bound evidence remains durable but needs a
new worker restored for automatic reopening; do not delete the marker, initialize
empty counters, or edit financial evidence. Hosted capacity/failover and mixed
fleet deployment have not been certified by the local PostgreSQL/Redis fixtures.

A rebuild that advances its cutoff over undelivered user/run outcomes first
publishes those applicable member baselines from SQL. Opening revisions and
retained historical treatment also refresh the user baseline. A member CAS
failure leaves the funder blocked; resuming its saved rebuild retries publication
before certification. This prevents an old-period correction from becoming
cutoff-covered while its user or run balance stays stale. Worker period discovery
also includes pending retired/rebuilding scopes. These ledger scans remain in
privileged recovery, never paid admission; scopes with no affected member evidence
skip them.


### Member projection journals

Migration `0418_member_journal_retention`, after `0417_recovery_trace_changes`,
adds a nullable `member_compacted_at` checkpoint and a concurrent partial index
for already-completed cleanup receipts missing that marker. It rewrites no rows.
The existing one-scope retirement poll also discovers prior completed closures
whose current retired authority still matches their token/generation/closure
epoch. This automatically adopts existing certified closures without resetting
their original `completed_at` or financial/rebuild evidence. Final member
publication runs outside database leases; a failed CAS or lost reply leaves the
marker pending. Successful completion sets each timestamp only if absent.

The existing user/run reconciliation queries retain every historical charge in
aggregate balances but omit a terminal attempt's replay field when its funder has
the exact closed-month certificate: retired status, completed rebuild token,
matching generation, next closure epoch and covering enrollment/event/replay
cutoffs. Manual retirement, current/open authorities, active holds and outcomes
newer than the certificate retain their fields. The grace/terminal checks remain
owned by the closed-month worker. No financial key receives a TTL.

Existing staged baseline publication atomically replaces each projection using
its revision CAS. A concurrent reserve/outcome invalidates a stale publication;
a lost successful publication reply can be retried without changing balances.
Compaction adds joins to the existing privileged recovery reads, with no new
per-attempt SQL or Redis deletion calls. Intermediate deletion still handles at
most 100 bindings/events per poll. Once those pages finish, one final user-month
and tenant-run baseline rebuild runs before durable completion. Their statement
counts are fixed, but their row counts are proportional to retained evidence. Baseline reads, in-memory
aggregation and staged writes still process retained evidence; this is not a
bounded-memory ledger rebuild. Admission performs no new reads.

A late correction remains in SQL. Before worker reopening, its post-certificate
sequence already excludes it from journal compaction. Reopening/reconstruction
then republishes the exact member field and corrected aggregate before advancing
the funder cutoff. Terminal replay remains covered by durable evidence. A run
crossing months retains its aggregate across all periods while only eligible
old attempt fields are omitted.

Disposable PostgreSQL/Redis checks qualify user and run cleanup with unchanged
balances, repeated publication, lost publication/deletion replies, duplicate
terminal delivery, active old holds, current-period exclusion and late correction
before/after reopening. Hosted worker execution, migration adoption, capacity,
failover and mixed-version drain remain installation-specific evidence. In a
mixed deployment an older reconciliation worker can repopulate the compacted
journal without losing balances; verify all publishing workers have adopted the
new predicate before claiming sustained storage reduction. Deploy the additive migration first
and drain old reconciliation publishers before starting the new retirement
worker. Old binaries ignore the new marker and remain financially compatible,
but could repopulate a journal after a new worker marked it compacted. A mixed
publisher rollout therefore requires an exact-target operational retry after the
drain; do not assume storage convergence from migration adoption alone. No hosted
publisher inventory or drain has been performed here. Aggregate member/run
identities and immutable SQL audit history still have their existing retention.


### Continuous settlement and receipt projection

Committed settlement events drain on a lane independent of scheduled recovery. Each pass visits at most two
tenants concurrently, claims at most 100 events per tenant and retains the existing 20-second Redis I/O budget.
Productive passes continue; empty/error passes wait ten seconds, without committing an empty claim. The worker
uses four Redis connections across settlement and scheduled recovery.

Financial receipt projection runs independently of Redis connectivity. It claims only `record_llm_usage`,
`record_llm_request_snapshot` and `release_llm_budget_reservations`. Full workers run that lane separately from
the general outbox; financial-only and reporting-only workers also own it. Arbitrary callbacks and provider jobs
remain excluded. Current outbox writer grants, per-row claims, retries and commit boundaries are unchanged.

Migration `0445_financial_projection_queue` creates the fixed-handler partial index concurrently and repairs an
invalid interrupted build. It does not disable existing settlement schedules, so an older worker can still run
its scheduled handler during an application rollback. New workers no longer register that obsolete handler.

The current optimistic inline receipt application remains enabled. Newer cost summaries and foreground recovery
consume these projections before publishing their results. The independent financial worker provides durable
retry and financial-only/reporting composition; it does not remove the current fast path.
