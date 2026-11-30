# Durable conversation maintenance progress

Memory and Wiki have separate tenant-local completion cursors in
`conversation_maintenance_progress`. Redis remains a debounce/suppression aid;
its eviction, expiry, or absence cannot erase completion evidence.

The debounce generation and the one-shot forget marker both use the exact tenant
and conversation IDs in Redis and in the local fallback. A save leaves the review
eligible. A forget suppresses one memory review for that conversation and leaves
wiki processing eligible. During an upgrade from the conversation-only keys, let
old workers finish pending forget reviews before switching workers. Old keys
carry no tenant identity. Their maximum lifetimes are five minutes for debounce
and one hour for forget markers.

## Enrollment and rollout

Migration `0220_maintenance_progress` creates empty progress state and a tenant
enrollment epoch. It neither scans, backfills, nor marks historical
conversations complete.

A conversation enrolls on its next activity, at the epoch boundary. The initial
cursor is the sequence immediately below the first part that started at or after
`eligible_since`:

```sql
completed_seq = COALESCE(
    MIN(seq) FILTER (WHERE started_at >= eligible_since) - 1,  -- first post-epoch row
    MAX(seq),                                                  -- wholly pre-epoch
    -1)                                                        -- no parts yet
```

Everything predating the system counts as done and is never reviewed or paid
for; the first post-epoch part and everything after it is pending. The rule is
idempotent and independent of run boundaries, so re-running enrollment cannot
move the boundary. It follows start order, not sequence order: part sequences
are block-reserved and `started_at` is caller-supplied, so a row written after
the epoch can carry a lower sequence than one written before it. Taking the
prefix below the first post-epoch row — rather than the highest pre-epoch
sequence — is what keeps the invariant that no content created after the epoch
is silently declared processed. A conversation with no post-epoch activity
enrolls fully complete and cannot be claimed, so enrolling costs nothing.

This restores Memory and Wiki for conversations that existed before the
migration without paying for their back-transcript. It is not a claim that
history was handled: pre-epoch parts remain intact and unprocessed.

Apply the migrations before running this code. Keep both sleep-time maintenance
switches disabled during an approved rollout, then resume a small cohort with
historical recovery still disabled. Do not enable all old conversations to make
a rollout appear complete. The recovery handler dispatches from the durable
pending-work queue, so setting the recovery flag dispatches real, paid work. Enable
it only after a cohort has been observed, and lower its per-tick `scan_limit` first.

For a separately approved single-conversation review of back-transcript — the
deliberate opt-in that boundary enrollment declines to make — use bound
parameters in a tenant-scoped administrative session:

```sql
INSERT INTO conversation_maintenance_progress
    (conversation_id, operation, structural_version)
SELECT c.id, operation, c.structural_version
FROM conversations c
CROSS JOIN (VALUES ('memory'), ('wiki')) AS operations(operation)
WHERE c.id = :conversation_id AND c.owner_user_id = :owner_user_id
  AND c.is_active AND c.scope_partition_key IS NULL
ON CONFLICT (conversation_id, operation) DO NOTHING;
```

This forces the cursor to `-1`, which is why it is a reviewed spend decision:
unlike boundary enrollment, it commits to reviewing the entire back-transcript.
Each run still applies the bounded source window, but an enrolled long
conversation can continue through multiple windows. This SQL is an operator
procedure, not permission to execute against any live environment.

New conversation parts and the enrollment epoch both use UTC timestamps without timezone.
Migration 0396 sets the part default explicitly so database sessions in another timezone cannot
move new turns behind the enrollment cursor. Earlier timestamps retain their recorded values.

## Claims and completion

Each `(conversation_id, operation)` row admits one random claim token through a
conditional update. The claim records an upper sequence bound. Before calling a
provider, the worker freezes the actual reviewed prefix and its SHA-256 digest.
Only identifiers, sequences, a digest, outcome, and timestamps are durable; no
transcript, prompt, model response, or copied provider artifact is stored here.

A completion transaction briefly locks the conversation, re-reads at most 1,000
reviewed source rows, verifies their digest, and conditionally advances the cursor
using the exact token and original cursor. It releases the connection before and
after that short transaction; no database connection or transaction is held across
provider calls. New rows beyond the frozen prefix remain pending. An edit to a
reviewed row prevents completion, while normal streaming changes elsewhere in
the conversation do not invalidate that prefix. A streaming row is never skipped
over by the review window.

Success, unchanged, and deliberate no-action dispositions complete only that
operation. Explicit memory suppression and validated Wiki decisions not to
create/update are no-action dispositions. Missing or malformed responses are not
unchanged. Disabled memory does not consume its pending cursor.

This is incremental processing of the selected source prefix. It does not
automatically re-review already completed historical prefixes after edits or
regeneration; such reprocessing requires an explicit, bounded reconciliation
decision. The structural-version value is diagnostic context, not an instruction
to replay all history when the general conversation revision changes.

## Interrupted and uncertain work

Claims have no automatic lease-expiry takeover. An interrupted claimed operation
stays pending but cannot make another paid call until reconciled. The independent
operation can continue. A restart, Redis reset, or a recovery scan pass does not
clear the claim: the scan skips claimed rows rather than stealing them.

Cancellation or a known failure before the first embedding/chat provider dispatch
releases the exact token-fenced claim, even if its review digest was already
prepared. Once any provider dispatch begins, cancellation retains the claim.

Before provider dispatch, a known preparation failure can release the claim.
After dispatch begins, provider errors, application errors, malformed results,
and interrupted completion leave a visible claim. Inspect its sequence range,
digest, timestamps, operation, and corresponding existing provider-dispatch
attempts, usage records, outbox settlement, and memory/Wiki writes. Do not equate a
missing completion record with a failed provider call or an absent write.

There are unavoidable ambiguity windows:

- A provider can accept/charge a request before its response is observed.
- Memory/Wiki writes can commit before the completion cursor commits.
- A completion commit can succeed before the process observes its result.

The last case is safe on rerun because the cursor is already durable. The first
two retain their claim to avoid automatically duplicating spend or applied work.
Existing provider-attempt/outbox accounting continues to own charge settlement;
maintenance progress does not create a second funding ledger. Memory and Wiki
chat calls carry the claim token as their existing usage `call_id`, with the
conversation ID, to correlate review calls during reconciliation. Embedding
accounting continues through its existing provider-attempt path. This is not a
universal exactly-once provider or side-effect transaction.

An operator must first stop/drain affected workers and establish which side
effects occurred. Only then may a separately reviewed, token-conditional repair
complete the exact reviewed interval or release a verified safe-to-retry claim.
Never clear all claims, reset all cursors, or use elapsed time alone as proof of
safety.

## Automated reconciliation

The in-process release above covers every interruption a live coroutine can
observe. It cannot cover a process that is killed, because the flag it depends
on — "has any provider dispatch started for this claim?" — lives in that
coroutine and dies with it. What is left parked is therefore residue: a worker
killed mid-flight, or one whose own release could not reach the database.

The `sleep_time_maintenance_reconciliation` scheduled job resolves that residue
where durable evidence settles it, and only there. It makes no provider call,
holds no connection across other work, and consults no clock. It is enabled per
process by `AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED` (exactly `true`/`false`,
defaulting to `false`), independently of the two sleep-time spend switches because
it cannot itself spend.

Reconciliation is deliberately stricter than the in-process release. That
release may free a claim whose digest is already frozen, because it *knows*
dispatch has not started. Reconciliation does not know, so it never infers
dispatch state from a frozen digest. Each parked claim resolves to exactly one
of three dispositions:

- **Never dispatched.** `review_digest IS NULL` under a live claim token. The
  freeze is the digest's only writer and commits in its own statement before
  dispatch, and abandonment clears token and digest together, so a NULL digest
  under a live token still proves that token never dispatched. The claim is
  released for retry with no cursor movement, and takes the same no-progress
  accounting as any other put-down, so a conversation that reliably kills its
  worker backs off instead of retrying on every event. The releasing statement
  re-checks both the token and the NULL digest, so an owner that is merely slow
  rather than dead wins the race: its freeze either lands first and cancels the
  release, or fails afterwards on the same token fence — before it can reach a
  provider.
- **Applied.** `application_outcome` is recorded in the same transaction as a
  memory/Wiki write, or immediately after a validated no-op returns. Its write
  re-checks the claim token, original cursor, frozen interval, and digest.
  Reconciliation may complete this interval through the ordinary digest-fenced
  completion path without rerunning either the provider or the effect. The
  marker is cleared with the claim after completion.
- **Unresolved.** Everything else. Provider settlement alone proves that a
  response was paid for, not that its resulting effect or validated no-op was
  applied. A frozen digest without application evidence is
  ambiguous in both directions: the owner may have died after the freeze but
  before dispatch, a state it would itself have released had it lived, or it may
  have dispatched and then died. A claim whose only terminal outcomes are
  no-spend `rejected` ones stays too — one logical call can arm several attempts
  (litellm retries append `:retry:<n>` to the usage event key) and an attempt
  left in `unknown` carries no `call_id` at all, so "every terminal outcome was
  a rejection" cannot be shown to mean "every attempt was". The claim stays
  exactly as it is.

A NULL digest paired with dispatch evidence is a contradiction, not a release:
it would mean a dispatch preceded the freeze that is supposed to commit first.
Such a claim is kept and reported, so a future reordering surfaces as a stuck
claim rather than as a silent double charge.

Provider correlation remains diagnostic evidence for unresolved/stuck claims.
The correlation is `provider_attempt_transitions.payload->>'call_id'`, which is
the retained usage event stamped with the claim token. It exists only for
terminal (`settled`/`rejected`) attempts. `dispatch_evidence` never captures a
`call_id`, and the stale-dispatch reaper settles an abandoned attempt with
`call_id = NULL`, so an attempt whose owning process died mid-dispatch stays
uncorrelatable by design. Neither settlement nor its absence authorizes cursor
movement.

A claim observed unresolved by `STUCK_CLAIM_OBSERVATIONS` consecutive passes is
reported through `sleep_time.maintenance_claim_stuck` and the
`sleep_time_maintenance.stuck_claims` gauge. That counter counts observations,
not elapsed time, and authorizes nothing. Reporting is the whole remedy for an
unresolvable claim: it stays parked for an operator.

## Bounded no-progress retry

`failure_streak` and `retry_not_before` bound repeated failure per
`(conversation, operation)`. Every statement that puts a claim down applies the
same accounting: completion, in-process abandonment, and reconciliation's
release. A completion resets the streak; a deliberate no-progress disposition
(`insufficient_content`, `no_parts`, `paused`, `skipped_disabled`) leaves it
untouched, so a short conversation that has not yet accumulated reviewable
content is never penalised. Cancellation (`cancelled_before_dispatch`,
`claim_acquisition_interrupted`) is treated the same way: a graceful drain
cancels in-flight maintenance on every rollout, and charging that to the failure
budget would suspend healthy conversations after eight uneventful deploys. Every
other outcome — including any new outcome — increments the streak
and defers the next claim by `min(300s * 2^streak, 6h)`. After
`MAX_NO_PROGRESS_STREAK` consecutive failures the operation stops being admitted
entirely until an operator clears `failure_streak`. This generalises the
single deterministic pricing circuit: any recurring failure backs off instead of
paying on every event. Applying it to abandonment matters most: a deterministic
preparation failure releases its own claim cleanly and would otherwise re-claim
and re-fail on every conversation event forever.

The post-run claimable-work check that preserves a newer turn's wake-up applies
the same admission bounds, so a suspended or backed-off operation does not buy a
wake-up that must immediately give up.

One reconciliation pass costs at most `5 + 3C` statements — load claims,
correlate evidence, release undispatched, record unresolved observations, count
suspended operations, plus three per completed claim — where `C` is capped by
the job's `completion_limit`; `batch_limit` caps the claims read. `4` is only
the floor, when no claim is releasable. That cost is independent of the number
of parked claims, and the suspended-operation count is served by the partial
index `maintenance_failure_streak_idx` on `failure_streak > 0`, so it does not
scan the whole progress table as enrolment grows.

The parked-claim scan is ordered by unresolved-observation count and then park
time, so a permanently unresolvable claim — the expected steady state for a
process that died mid-dispatch, whose abandoned attempt the stale-dispatch
reaper settles with `call_id = NULL` — sorts behind newly parked claims and
cannot crowd them out of a bounded batch. That is still an observation count,
not a clock, and it authorizes no takeover.

## Pending-work scheduling

The `sleep_time_memory_recovery` job is a safety net for activity whose
event-driven task was interrupted. It selects work from
`conversation_maintenance_progress`, not by conversation age: a conversation is scheduled only when it holds an enrolled row whose
`claim_token` is NULL and a live, top-level persisted conversation part exists
beyond `completed_seq`. An un-enrolled or already-complete conversation therefore
cannot consume a scan slot. A claimed row is skipped and never stolen; claim
reconciliation owns those.

That predicate lives once, as `_CLAIMABLE_WORK` in
`framework/memory/maintenance_progress.py`, and is composed into all three places
that ask whether maintenance is pending: the `claim_maintenance` update, the
post-run `has_claimable_maintenance` wake-up check, and this scan. The scan
therefore cannot offer a conversation whose claim would immediately be refused,
and the three cannot drift into different notions of pending. Only owner scoping
differs between them: a claim and a wake-up bind one user, the scan accepts any
owned conversation.

Rows are ordered least-recently-attempted first (`min(updated_at)` over the
conversation's pending operations). Both claiming and releasing stamp
`updated_at`, so an attempted conversation rotates behind the rest of the
backlog and the oldest rows cannot monopolise every tick. A tick issues one
statement and schedules at most `scan_limit` conversations (default 100,
lowerable per tenant through the job config for a staged resume).

That cap bounds what a tick schedules, not what it reads. Pendingness uses an
indexed existence probe into persisted conversation parts, while the fairness
ordering is over an aggregate (`min(p.updated_at)`). The tick may therefore read
every unclaimed enrolled row, probe for source work, aggregate, sort, and only
then apply `scan_limit`; its cost is proportional to enrolled rows rather than
to `scan_limit`. A partial progress index was measured and rejected because the
planner never chose it and no index can serve the aggregate ordering. The
existing `(conversation_id, seq)` part index serves the source existence probe.

The scan reaches only enrolled conversations. A conversation whose very first
maintenance attempt is interrupted before any claim is never enrolled and is not
recovered by the scan; its next activity enrolls it at the boundary and it
proceeds normally from there.

`next_conversation_part_seq` remains the claim's upper fence, but it is not an
admission signal: the counter is block-reserved and can sit far ahead of the
highest persisted part. Admission from persisted live parts prevents an unused
reservation from making a completed conversation look pending forever.

## Validation and cost boundary

Per admitted operation, progress adds two claim statements, one freeze
statement, one post-application evidence statement, and three completion
statements (including the bounded source recheck), in short transactions. A
successful bounded run performs one final claimable-work query so
a newer turn cannot lose its wake-up behind an older in-flight claim. The normal
transcript read is one additional statement. The count is independent of the
number of source rows up to the 1,000-row cap. Boundary enrollment adds no
statement: it is a subquery inside the existing claim insert, evaluated only on
the claim that enrolls each operation — twice per conversation, once for memory
and once for wiki — and bounded by that one conversation's parts. Completed or
un-enrolled operations return before transcript/provider work. The recovery tick
is likewise one statement that schedules at most `scan_limit` conversations, but
its own read cost grows with the tenant's enrolled rows, not with `scan_limit`.
Memory and Wiki may need different windows and therefore intentionally read
independently.

PostgreSQL tests cover concurrent claims, token fencing, source edits, new content,
tenant-database isolation, boundary enrollment, pending-work selection and its
fairness rotation, agreement between the scan, the wake-up check and the claim,
bounded statement counts, and crashes at provider/application/completion
boundaries. Provider boundaries use test doubles;
these checks do not prove a live provider invoice or deployment.

See [sleep-time containment](sleep-time-containment.md) for the process switches.
Rollback must preserve durable completion tables; downgrading `0220` is rejected
because dropping them can reintroduce paid replay. Rolling application code back
to a Redis-only checkpoint implementation also loses the protection, so keep
maintenance paused during such a rollback.
