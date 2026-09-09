# Durable conversation maintenance progress

Memory and Wiki have separate tenant-local completion cursors in
`conversation_maintenance_progress`. Redis remains a debounce/suppression aid;
its eviction, expiry, or absence cannot erase completion evidence.

## Enrollment and rollout

Migration `0220_maintenance_progress` creates empty progress state and a tenant
enrollment epoch. It does not scan, backfill, or mark historical conversations
complete. Conversations created after that epoch enroll lazily. Existing
conversations, including those receiving new messages after the migration, stay
un-enrolled until explicitly selected. Their parts remain intact and unprocessed.
This is an intentional containment boundary, not a claim that history was handled.

Apply the migration before running this code. Keep both ES-290 maintenance
switches disabled during an approved rollout, then resume a small cohort with
the reserved recovery flag disabled. Do not enable all old conversations to make
a rollout appear complete. The recovery handler remains deliberately inert even
if its flag is set to `true`; ES-292 must provide durable, bounded pending-work
scheduling before recovery can be enabled.

For a separately approved single-conversation enrollment, use bound parameters
in a tenant-scoped administrative session:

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

The initial cursor is `-1`: no content is silently declared processed. Each run
still applies the bounded source window, but an enrolled long conversation can
continue through multiple windows. Enrollment is therefore a reviewed spend
decision until the later workload/retry controls are available. This SQL is an
operator procedure, not permission to execute against any live environment.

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
operation can continue. A restart, Redis reset, or invocation of the reserved
recovery handler does not clear the claim.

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
defaulting to `false`), independently of the two ES-290 spend switches because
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
the retained usage event ES-291 stamps with the claim token. It exists only for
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
other outcome — including one a later change introduces — increments the streak
and defers the next claim by `min(300s * 2^streak, 6h)`. After
`MAX_NO_PROGRESS_STREAK` consecutive failures the operation stops being admitted
entirely until an operator clears `failure_streak`. This generalises ES-290's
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

## Validation and cost boundary

Per admitted operation, progress adds two claim statements, one freeze
statement, one post-application evidence statement, and three completion
statements (including the bounded source recheck), in short transactions. A
successful bounded run performs one final claimable-work query so
a newer turn cannot lose its wake-up behind an older in-flight claim. The normal
transcript read is one additional statement. The count is independent of the
number of source rows up to the 1,000-row cap. Completed or un-enrolled operations
return before transcript/provider work. Memory and Wiki may need different windows
and therefore intentionally read independently.

PostgreSQL tests cover concurrent claims, token fencing, source edits, new content,
tenant-database isolation, historical enrollment, bounded statement counts, and
crashes at provider/application/completion boundaries. Provider boundaries use
test doubles; these checks do not prove a live provider invoice or deployment.

See [sleep-time containment](sleep-time-containment.md) for the process switches.
Rollback must preserve durable completion tables; downgrading this migration is
rejected because dropping them can reintroduce paid replay. Rolling application
code back to a Redis-only checkpoint implementation also loses the protection,
so keep maintenance paused during such a rollback.
