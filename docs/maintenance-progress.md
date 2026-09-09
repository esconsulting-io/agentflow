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
safety. ES-293 owns the bounded automated retry/reconciliation policy.

## Validation and cost boundary

Per admitted operation, progress adds two claim statements, one freeze statement,
and three completion statements (including the bounded source recheck), in short
transactions. A successful bounded run performs one final claimable-work query so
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
