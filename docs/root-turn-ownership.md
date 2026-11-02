# Root-turn ownership

One owner at a time runs a conversation's root turn: a foreground `/chat` turn
or a background follow-up (goal start, goal wake, goal progress, artifact
action, background completion, child-message wake). Ownership is the
PostgreSQL lease in `conversation_root_turn_leases`
(`framework/services/conversation_root_turn_service.py`), held through
`hold_root_turn` (`framework/utils/conversation_serializer.py`).

## Contract

- **Order.** A chat turn admits its input (the user part is committed), starts
  its run, then waits for the lease, then prepares history. A cancel or timeout
  while waiting settles the run and keeps the input. Admission still rejects a
  second foreground turn with `409 turn_in_flight`.
- **Capacity first.** Worker capacity (SSE slot, batch worker slot,
  interim-wake slot) is acquired before the lease. No code waits for capacity
  while holding a lease.
- **Lease.** 60 s validity, renewed every 20 s. A failed renewal retries with
  backoff until 10 s before the conservative expiry; only a replaced owner or
  exhausted validity revokes authority and cancels the owning task.
- **Fencing.** Root-history writes (parts, seq reservation, conversation
  metadata, memory checkpoints, run create/finalize, guardrail evaluations)
  made inside a bound turn take `FOR SHARE` on the lease row in their own
  transaction and verify owner, generation and expiry. The lock wait is bounded
  to 5 s for that statement only. Writers outside a bound turn (input
  admission, outbox, background children) are not fenced.
- **Settlement before release.** Every run bound to a lease is finalized
  before the lease is released. If finalization fails, the run is still settled
  as failed (`settle_conversation_run`) and the turn reports failure; success
  memory is scheduled only for a run that settled as completed.
- **Inherited tasks.** Tasks spawned inside a turn inherit its lease and are
  fenced while the turn is live. Once the owner releases cleanly they write as
  independent writers; after authority loss their fenced writes fail.
- **Orphans.** One orphan predicate, two entry points.
  `ConversationService.reap_orphaned_run` fails an in-flight run whose lease
  generation was superseded or whose owner expired, or a run without a live
  owner that stopped heartbeating for 15 minutes. It runs on takeover of an
  expired owner, when a run blocks admission, on dedup replay, and from
  conversation stream stale detection, and always fires the run's completion
  callback and stream notification. `ConversationService.sweep_orphaned_runs`
  (the `conversation_run_reaper` worker) applies the heartbeat branch of the
  same predicate in bulk so unattended conversations recover too; both write
  the same `OrphanedConversationRun` shape. A cleanly released lease is never
  treated as a dead owner.
- **Busy.** A chat turn that cannot acquire the lease within 960 s fails its
  run and returns `503 root_turn_busy` with `Retry-After`.

## Background turns

A background tool or sub-agent completion, and a child's message to its parent,
reach the root agent as a durable batch job (`background_completion_follow_up`,
`child_message_wake`). The outbox handler only commits the job; the job runs the
root turn under `hold_root_turn`. Both jobs share one lifecycle
(`framework/batch/internal_wake_jobs.py`): claim, cancellation registration,
heartbeat, a bounded turn, and completed / cancelled / deferred / retried / failed
outcomes. A child message wake carries only the saved message part's id.

- **Foreground first.** A background turn never waits. An admitted foreground
  run (`foreground_run_filter()`), a busy lease or full wake capacity defers the
  job without spending a retry attempt. A foreground run admitted while a
  background turn is generating makes it yield before its next model call.
- **Capacity after admission.** Child-message wakes take an interim-wake slot
  without waiting, and only once the lease is held.
- **One validation.** A job validates its source once, under the lease: the
  lease fence first, then the job claim, then the source job and its
  conversation access.
- **Receipts.** Each background turn's hidden seed is a child-notice receipt.
  Its seq stays in the conversation's `unconsumed_receipt_seqs` until a root run
  completes successfully with that seq in its input history; the receipt is
  consumed in the same transaction that records the run's completion, so a
  finalization that fails consumes nothing. Unconsumed
  receipts are kept verbatim through compaction and checkpoint windows, so
  delivery never depends on the summarizer. A rerun of a job whose receipt was
  already consumed is skipped.
- **Liveness.** A committed intent or pending job keeps the conversation
  stream active (`pending_collaboration`) until its turn settles.

## Rolling deploys

Pods built before this contract serialize root turns only through the Redis key
`agentflow_conversation_follow_up_lock:{tenant}:{conversation}` (960 s TTL).
Pods on this contract claim that same key before acquiring the PostgreSQL lease
and hold it until release, so a rolling deploy never interleaves turns between
the two protocols. When Redis is unavailable a pod continues under the
PostgreSQL lease alone, matching the Redis-only protocol's local fallback.

The Redis key claim is removed in the release after every API and worker
replica runs this contract. Before that release ships, confirm no replica runs
an image older than this contract.
