# One-funder recovery

This is recovery infrastructure, **not paid-surface activation**. Paid-surface
dispatch must enroll attempts before admission, consume the exact generation returned by recovery, and
prove dispatch gating. Deploying this change neither initializes Redis balances nor
changes which authority admits ordinary chat. Never invoke these operator recovery commands implicitly during deploy or a
missing-key read. The automatic initialization lane described below has a
separate ownership contract.

## Safety contract

- Budgets are always enforced; there is no configuration that dispatches over
  cap or without Redis admission. Every provider call (chat, Responses, helpers,
  embeddings, provider batches) requires an active durable authority, captured
  request prices, a funder binding and a granted Redis reservation before
  dispatch. See "When the budget authority is unavailable" below.
- A previously dispatched, unbound unknown attempt with no saved hold cannot be
  repaired by rerunning budget activation. Its outcome needs provider evidence or
  an explicitly reviewed treatment of that unknown exposure. Do not infer a free
  call from a timeout or zero reservation, reset its policy, or extend migration
  `0231_legacy_attempt_cutoff` to include new calls.
- A new provider timeout fails that call, not the entire funding pool. Its
  durable binding retains the captured request ceiling as reserved exposure;
  other chat and embedding calls can use the remaining capacity. Reconciliation
  and a projection rebuild preserve that reservation without requiring a
  historical exclusion. Repeated unresolved calls can consume the cap or active
  attempt capacity; timeout alone does not authorize releasing their exposure.
  A later receipt settles the actual cost once, while an authoritative no-spend
  outcome releases the hold through the ordinary delivery lane.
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

## When the budget authority is unavailable

Admission fails closed; nothing here dispatches a provider call without a
reservation.

- **API startup.** `start_funder_runtime` connects to `REDIS_URL` during
  application startup and the process fails to start when it cannot
  (`chat_budget_runtime_unavailable`). Restore Redis reachability and restart
  the API; there is no degraded mode to fall back to.
- **Redis errors on a running API.** The call is refused before dispatch:
  `chat_budget_admission_blocked` is logged, the attempt is recorded as
  `rejected` with no spend, and the affected authority is marked for audit
  (`funder_authorities.reconciled_at` cleared). Agent chat runs fail with
  `error_category: budget_enforcement`; direct HTTP endpoints return
  `503 budget_enforcement_unavailable`. Calls already dispatched keep their
  holds; their outcomes are delivered once Redis is reachable again.
- **Worker lane.** The funder recovery worker reconnects every 30 seconds while
  Redis is unreachable (`funder_recovery_authority_unavailable`). Once it is
  back, the every-minute `funder_hourly_reconciliation` job audits authorities
  marked for audit, and rebuilds missing or corrupt funder state from
  PostgreSQL evidence. `funder_settlement_delivery` republishes missing user and
  run projections (`user_projection_missing`, `run_projection_missing`)
  that admission flagged for recovery.
- **First use.** A tenant month with no exposure-bearing attempt and no
  attributed ledger spend has an exactly empty user projection (and a tenant
  with no run exposure an empty run projection). Admission publishes that empty
  projection on the first call (`user_budget_projection_first_use`,
  `run_budget_projection_first_use`), so a new tenant's or new month's first
  chat is admitted. Once any exposure is recorded, a missing projection is
  refused and left to the worker's rebuild.
- **Not enrolled or still initializing.** A funding pool with no active
  authority for the current month refuses dispatch until the background lane
  enrolls it (`budget_initialization_outcome`) or an operator runs the commands
  below. Do not initialize an existing paid month at zero to restore traffic.
- **Escalate** to the operator commands below when an authority stays
  `rebuilding` or blocked after Redis is healthy, using `inventory` and
  `rebuild`/`resume` for that tenant, funder and month.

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
attempts or positive ledger spend. **It is not a legacy backfill tool.** Paid-surface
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
replay capacity are explicit pre-activation gates that this command does not provide.

## Historical unbound timeouts

Migration `0252_historical_exposure_holds` provides an append-only approval record
for an **unknown**, unbound attempt in an existing authority that tracks legacy
history. Generic schema migrations do not approve particular historical exposure.
Installation-specific approved repairs belong in the owning extension migration lineage.
New dispatches must already have captured prices and bindings. A bound
timeout keeps its original reservation and can be recovered without stopping all
remaining capacity. This operator path handles older calls that lack that contract.

First use `blockers` with the same deployed extension configuration, exact tenant,
environment, month and subject as `inventory`. It returns bounded, read-only pages
of attempt IDs, evidence digests, phases and captured ceilings. It prints neither
prompts nor credentials. Continue with `--after-attempt-id` when reported.

```sh
python scripts/recover_funder_authority.py blockers --tenant TENANT \
  --environment ENVIRONMENT --period YYYY-MM-01 --subject SUBJECT_KEY --limit 100
```

Seek provider outcome/usage evidence first. An unknown outcome, zero captured
ceiling or current catalog rate is insufficient to authorize zero spend. If an
exact outcome cannot be recovered and a hold is chosen, a financially authorized
operator must approve a **positive exposure amount** and record the decision reference and reason.
This is accepted financial risk, not a measured charge or guaranteed upper bound.
The software cannot determine that historical amount automatically. Do not use
an arbitrary token amount merely to restore service.

An alternative in migration `0253_historical_exclusions` is an explicitly
approved **unreserved exclusion** for one inspected historical unknown, unbound
attempt. This accepts financial uncertainty without a hold: available capacity
can be overstated until actual usage evidence arrives. It is not a zero charge,
no-spend outcome, or deletion of history. No new bound call is eligible.

```sh
python scripts/recover_funder_authority.py exclude-exposure --tenant TENANT \
  --environment ENVIRONMENT --period YYYY-MM-01 --subject SUBJECT_KEY \
  --generation INSPECTED_GENERATION_UUID --attempt-id ATTEMPT_UUID \
  --evidence-digest INSPECTED_EVIDENCE_DIGEST --actor OPERATOR --reason INCIDENT \
  --approval-reference APPROVAL_REFERENCE --confirm-exposure-unreserved
```

There is no amount argument. The immutable exclusion is mutually exclusive with
a positive hold. It marks the same authority dirty for fenced recovery; the
normal hourly lane can start a fresh run after the old lease expires. Verify
`active` authority and successful tenant-default chat and KB creation afterward.
The original unknown outcome stays unresolved in the audit. Any later actual
receipt still fences recovery and is counted in full, including above the cap.
Other historical calls require individual approval. Application rollback retains the audit;
older code does not honor exclusions and may close admission on reconciliation.

### Installation-owned deployment repairs

An extension can record an already approved, exact-attempt exclusion in its own
migration lineage after Core migration `0253_historical_exclusions`. Customer
database names, record IDs and incident approvals belong in that extension,
while the shared audit and recovery contracts remain in Core. The repair must
verify environment, funder, month and evidence digest, capture the locked current
generation, and preserve original evidence, caps and recorded spend.

The exclusion trigger marks the authority dirty. The dedicated recovery lane
polls every minute and rebuilds eligible expired worker-owned authorities; the
migration does not publish Redis state itself. Verify active authority and the
original failing chat/KB journey after the composed API/worker release. Reapply
and application rollback must preserve the immutable audit. Any later actual
charge is counted in full.

The following template mutates accounting state and requires explicit operational
approval. Substitute the inspected generation, attempt and digest, and the
independently approved amount; no amount is prescribed here.

```sh
python scripts/recover_funder_authority.py hold-exposure --tenant TENANT \
  --environment ENVIRONMENT --period YYYY-MM-01 --subject SUBJECT_KEY \
  --generation INSPECTED_GENERATION_UUID --attempt-id ATTEMPT_UUID \
  --evidence-digest INSPECTED_EVIDENCE_DIGEST --exposure-usd APPROVED_POSITIVE_USD \
  --actor OPERATOR --reason INCIDENT --approval-reference APPROVAL_REFERENCE \
  --confirm-exposure-approved
```

The PostgreSQL login must have recovery membership. The database rechecks the
tenant, environment, subject, month, generation, immutable evidence and absence
of a binding, receipt or fixed legacy cutoff. Exact retries return `existing`;
conflicting approvals fail. Preserve the original inspected generation for a
lost-reply retry. The record cannot be edited/deleted or enrolled as a new dispatch.
This action marks the authority rebuilding and makes no Redis or provider calls.

After every blocker has valid treatment, the normal recovery lane can resume its
owned dirty authority. The existing exact-target `repair` command remains available
for operator-owned work. A live lease must be resumed by its owner. An expired rebuilding lease
allows a fresh fenced run; never edit its timestamps. Recovery seeds reserved
exposure and active-attempt counts alongside unchanged recorded spend, refreshes
the historical user baseline, and verifies the generation/revision before opening
remaining capacity. An interrupted run remains closed and is safely resumable.

A late measured receipt invalidates the old snapshot. The next fenced rebuild
replaces its hold with the full actual charge exactly once, even if that charge
exceeds the approved amount. A proven terminal no-spend transition likewise
releases the hold through recovery, never through timeout age. The original
unknown transition and approval remain in the audit. Hold amounts themselves
are never presented as measured usage in cost reports.

Monitor `historical_provider_outcomes_unresolved` (at most 20 sampled attempt IDs
plus a truncation flag), `historical_provider_exposure_retained`, expired leases,
and outstanding historical holds. KB creation now returns `budget_unavailable`
with recovery guidance, or `budget_exceeded` for insufficient capacity, while
retaining source inputs and cleaning provisional resources as before.

Application rollback preserves this schema/audit. Old code continues refusing
unresolved history; do not downgrade/re-upgrade the Alembic stamp or delete holds.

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
new chats are needed to test this inactive engine. Denied-chat proof, hosted
mixed-load, recovery-window and exact-composition evidence belong to paid-surface
activation.

Managed Redis readiness uses `INFO memory` (not `CONFIG`) and accepts only those
two tested policies. Financial keys must remain persistent; TTL-bearing legacy
reservations are not protected by this contract. OOM is an unavailable authority,
not spare capacity: preserve delivery intents and retry the same evidence after
capacity recovers. See [the authority contract](../funder-redis-authority.md) for
the isolated pressure test and paid-surface cutover boundary. Do not delete financial
keys, reset balances, or drain the mixed outbox to relieve memory pressure.

## Budget initialization inventory and explicit repair

### Automatic scoped enrollment

When `/api/v1/admin/budget/prepare` or paid-request first use encounters missing
policy or historical accounting without a monthly authority, it retains the
trusted funding path in `funder_enrollment_requests`. Unused budgets initialize
immediately without publishing a competing worker request. Historical accounting continues
to return unavailable until the financial worker enrolls that funder from its
retained evidence. Budget GETs remain read-only.

The worker re-resolves the saved path through the configured extension and
verifies the same funding identity before enrollment. It uses the current saved
policy and cap, the captured UTC month, and the existing cutover/rebuild fences.
It shares the first-use pool mutex, so an earlier enrollment request yields to
an in-progress fresh initialization rather than racing its authority insert.
Before scoped requests are consumed, the normal tenant handler persists all
loaded composition policy defaults through `reconcile_missing_tenant_budget`.
Missing registered policies therefore converge before scoped enrollment;
unregistered templates remain blocked instead of inventing a policy or cap.
Pooled children deduplicate to their shared funder. No external account scan,
manual database inspection, or operator manifest is required for this ordinary
scoped lifecycle.

Each poll claims at most ten enrollment requests with thirty-second leases and
a twenty-second processing deadline. Each enrollment replays at most one page;
the existing authority recovery lane resumes checkpointed work. Concurrent
workers claim disjoint requests. Interrupted claims become eligible after lease
expiry. A blocked request retains a redacted `last_error` and retries after one
minute, without starving other contexts. The structured
`budget.scoped_enrollment.outcome` event identifies tenant, subject, month and
outcome. Pending accounting, unresolved provider exposure, changed ownership,
missing recovery permissions and infrastructure failures remain closed.

Migration `0258_funder_enrollment_requests` must run before the new runtime.
It stores recovery intent only; application rollback retains pending requests.
Deployment and live recovery evidence remain separate from source tests.

Normal bootstrap persists genuinely absent registered policy templates. The
financial worker enrolls missing canonical tenant authority and resumes work it
owns. It does not take over an operator-owned run. Chat success in one context
therefore does not establish authority readiness for another context, and adding
a priced model does not require re-running budget activation.

The `inventory` action inspects one explicitly named tenant/environment/UTC month.
It includes the canonical unscoped tenant context even when no authority exists.
It also pages saved local authority keys; it does **not** discover external
accounts or invent a scoped identity from a stored hash. An unverifiable context
has a blocker rather than a healthy empty result.

```sh
# Read-only: optional --subject SUBJECT_KEY instead of paging.
python scripts/recover_funder_authority.py inventory --tenant TENANT \
  --environment dev --period YYYY-MM-01 --limit 100

# Continue only the same tenant, environment and period.
python scripts/recover_funder_authority.py inventory --tenant TENANT \
  --environment dev --period YYYY-MM-01 --limit 100 --cursor RETURNED_CURSOR
```

Output is JSON with `schema_version: 1`, exact `target`, per-context diagnostic,
`coverage_gaps`, and `next_cursor`. Policy presence, durable authority state, and
live Redis verification are separate fields. `ready` is an observation, not a
reservation, approval token or promise of enforcement headroom. A complete
inspection exits 0 even if a context is unready. Missing schema/access or an
invalid target exits nonzero and never becomes an empty healthy inventory.

Inventory uses read-only PostgreSQL transactions and bounded Redis reads. It
creates no policy, authority, receipt or lease and retires nothing. Page size is
1..100; database statement count is independent of page size (one additional
batched read for saved scope owners). Redis concurrency is at most two; each live
check has a three-second bound. SQL sessions close before Redis I/O.

`repair` requires the exact subject, actor and incident reason. It repeats the
current checks, verifies the configured environment, tenant context and physical
database name, and requires existing recovery-role membership. It never creates
roles, grants privileges, zeros a balance, deletes financial Redis state, drains
a mixed outbox, changes caps, or reprices historical charges.

```sh
# Historical enrollment needs separately verified writer quiescence.
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --actor OPERATOR --reason INCIDENT --confirm-legacy-writers-quiesced

# An absent scoped authority also requires a canonical BudgetContext manifest.
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --context-file /secure/context.json --actor OPERATOR --reason INCIDENT \
  --confirm-legacy-writers-quiesced

# Resume the reported run within its unexpired lease using the same actor.
python scripts/recover_funder_authority.py repair --tenant TENANT \
  --environment dev --period YYYY-MM-01 --subject SUBJECT_KEY \
  --run-id REPORTED_RUN_UUID --actor SAME_OPERATOR --reason INCIDENT
```

A context file is one bounded (32 KiB) JSON serialization of `BudgetContext`.
Use the loaded extension's canonical context for the exact persisted scope path,
including `funderSubject`, `policyTemplateId`, `overridePath` and any
`allowanceOverrideScope`, `allowanceOverrideUsd` (exact decimal string) and
`allowanceSourceVersion`. Display names do not authorize ownership. The command
re-resolves that path through the extension, compares its financial identity and
source version, and validates the saved cap owner and funding definition. A file
alone cannot authorize a missing owner or a foreign tenant. Existing authority
rows can supply identity only when their saved owner and extension definition
still agree; an unverifiable target needs a verified manifest or remains blocked.

Repair initializes only a genuinely absent selected policy through the shared
initializer. Retained versions without an active pointer are inconsistent and
refused. It uses existing cutover/rebuild/resume fences, preserving ledger
history, saved caps, accounting receipts, generation ownership and unknown
exposure hard stops. An already compatible, verified active authority is a no-op. The automatic
reconciler actor name is reserved and cannot be used to create operator work.
No `reconcile_missing` bypass is used by this operator action.

New-action exit codes: 0 verified completion/no-op (or complete inventory), 2
checkpointed and **closed** with `resume_run_id`, 3 explicit refusal, 4 inaccessible
target or failure. Argument-parser errors also exit 2 but occur before a run and
carry no resume ID. Old action exit behavior is unchanged. Expired, foreign or
conflicting runs are refused by `repair`; inspect them and follow the existing
explicit rebuild procedure instead of editing leases or letting the worker take
over operator ownership.

Deploying this code and approving a live tenant repair are separate operations.
Use inventory first, retain its bounded diagnostics, resolve blockers, and obtain
approval for the specific live mutation. Preview smoke tests do not establish
that a stuck tenant was repaired. For rollback, revert the application code while
preserving policy versions, ledger evidence, recovery rows and Redis keys; no
schema downgrade, stamp manipulation or destructive reset is part of this change.
