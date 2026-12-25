# Root-turn ownership

One owner at a time runs a conversation's root turn: a foreground `/chat` turn,
a conversation-backed direct tool/sub-agent or standalone invocation, or a
background follow-up (goal start, goal wake, goal progress, artifact action,
background completion, child-message wake). Ownership is the
PostgreSQL lease in `conversation_root_turn_leases`
(`agentflow_core/execution/root_turn_leases.py`), held through
`hold_root_turn` (`agentflow_core/execution/root_turn.py`).

## Contract

- **Order.** A chat turn admits its input (the user part is committed), starts
  its run, then waits for the lease, then prepares history. A cancel or timeout
  while waiting settles the run and keeps the input. Admission still rejects a
  second foreground turn with `409 turn_in_flight`.
- **Capacity.** SSE and batch-worker capacity are acquired before the lease.
  Interim-wake capacity is attempted without waiting after lease admission.
  No code waits for capacity while holding a lease.
- **Lease.** 60 s validity, renewed every 20 s. A failed renewal retries with
  backoff until 10 s before the conservative expiry; only a replaced owner or
  exhausted validity revokes authority and cancels the owning task.
- **Fencing.** Root-history writes (parts, seq reservation, conversation
  metadata, memory checkpoints, run create/finalize, guardrail evaluations)
  made inside a bound turn take `FOR SHARE` on the lease row in their own
  transaction and verify owner, generation and expiry. The lock wait is bounded
  to 5 s for that statement only. Generated conversation writes also require
  their server-issued run/response binding. Claimed children and protected
  outbox intents use the exact authority described below. Authorized input
  admission and independent system/accounting mutations retain their own
  existing boundaries; they do not grant generated-write authority.
- **Settlement before release.** Every run bound to a lease is finalized
  before the lease is released. If finalization fails, the run is still settled
  as failed (`settle_conversation_run`) and the turn reports failure; success
  memory is scheduled only for a run that settled as completed.
- **Inherited tasks.** Tasks spawned inside a turn retain its exact response
  scope. Releasing a parent lease never turns a detached coroutine into an
  independent writer. An actual claimed child uses its persisted request and
  current claim; a saved outbox intent uses only its original issuer.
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
(`agentflow_core/batch/internal_wake_jobs.py`): claim, cancellation registration,
heartbeat, a bounded turn, and completed / cancelled / deferred / retried / failed
outcomes. A child message wake carries only the saved message part's id.

- **Foreground first.** A background turn never waits. An admitted foreground
  run (`foreground_run_filter()`), a busy lease or full wake capacity defers the
  job without spending a retry attempt. A foreground run admitted while a
  background turn is generating makes it yield before its next model call.
- **Capacity after admission.** Child-message wakes take an interim-wake slot
  without waiting, and only once the lease is held.
- **One validation.** A job validates its source once, under the lease: the
  actual claim first, then the lease/run scope, then the source job and its
  conversation access. These checks share the mutation transaction.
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

## Response scopes and durable writes

The existing run's private `_writer_fence` metadata records its immutable tenant,
actor, run, lease owner/generation/attempt and server-registered response roots.
Compare registers its actual slots before dispatch, with at most four roots
including the primary. Children inherit their actual response root; parsing a
call-id suffix or using the latest conversation run is not authority. These
private fields are excluded from public run metadata and model context.

A root may generate new writes only while its exact lease is live and its
registered response scope is unrevoked. Normal completion or ordinary failure
seals already-committed protected intents in the same terminal transaction.
Sealing never authorizes another enqueue. Expiry, takeover, orphan recovery or
detached fallback finalization cannot manufacture a normal seal.

The protected outbox handlers are execution completion, agent text, agent
reasoning and conversation-backed LLM request snapshots. Only an explicitly
non-conversation snapshot is outside this rule; a missing legacy target is not
proof that it was non-conversation. Billing and provider accounting keep their
separate existing owners. Both inline and worker application load and validate
the stored handler/envelope, never a callback payload or successor's lease.

A claimed child's existing `_writer_intents` metadata retains only outstanding
protected outbox row IDs grouped by the exact claim generation/token/owner.
After the actual producer closes, its normal completion, ordinary failure,
controlled park or controlled deferral may seal that phase. A normal resume can
therefore preserve prior committed intents; a crash/takeover cannot seal its
unfinished phase. Cancellation and response revocation still override a seal.
Acknowledgement deletes the outbox row and removes its registry entry in the
same transaction; empty phase records are removed. Retention is bounded by the
existing durable backlog, not the number of historical resumes.

Protected mutations acquire locks in one order: actual child claim when
applicable, root lease when applicable, run/response scope, outbox row when
applying, then conversation/request/part/artifact entities. An unlocked outbox
or seal read is only a hint and must be revalidated under those locks. Replay
allows the original bound transaction and its actual nested savepoints; it
never installs live ownership or grants permission to enqueue another intent.

Stop, regeneration and compare selection revoke exact response scopes in the
same transaction as cancellation/replacement. Selecting a winner revokes its
recorded siblings without revoking the winner's shared root lease. A late loser
cannot write merely because cancellation has not finished draining. Revocation
is not a claim that external effects were undone or that Stop has completed.
The primary response also needs its own server-registered cancellation handle:
its public response root is the turn root, but selecting another winner must
not cancel the shared turn token. Whole-turn Stop still cancels every response.
When selection precedes settlement, terminal outcome comes from the actual
selected response, not an already-discarded primary or a fabricated success.

Artifact presentation also checks the exact selected private draft under the
publication locks: identity/type/conversation, owner/publisher/base markers,
content and type-sensitive state. Revision publication checks the published
base and selected private revision together, including state-only changes.
Existing server-managed field protections remain authoritative. A concurrent
change raises a conflict before publication/events/rebase; it is not silently
published as a newer selection.

## Durable Stop after producer loss

A durable client-request Stop closes its admission fence before signaling the
actual registered roots and cancelling their descendants. Normal producer
cleanup alone writes `client_request_execution_admissions.drained_at`.
A process or VM crash can permanently lose that callback; retrying it or aging
the run cannot create the missing evidence.

The existing subtree Stop worker can instead record `producer_recovered_at`
after validating the exact admitted run, its terminal state and complete writer
revocation, observing every actual producer handle inactive through healthy
Redis, and checking under a PostgreSQL lease-row lock that its recorded owner
was released, expired beyond renewal, or superseded. A live PostgreSQL owner
blocks recovery even if Redis lost its registration. Redis unavailability
defers settlement. Recovery never fills `drained_at`, seals unfinished writes,
or infers that external effects were undone. Descendant cancellation must still
complete before the public receipt confirms `STOPPED`.

An admission lost before `begin_client_request_execution` can settle once its
fence is closed and its root is visibly inactive: that same fence permanently
forbids crossing the executable boundary. The receipt is suppression/recovery
evidence, not a fabricated producer cleanup.

Migration0393 adds the nullable recovery timestamp and permits it as distinct
Stop proof. Existing rows and historical migrations are preserved. Old writers
can still record normal cleanup; application rollback preserves the new column
and confirmed recovery evidence. A reader that requires only normal cleanup may
remain conservative for a recovered admission after rollback.

`test_subtree_cancellation_settlement.py` covers actual admitted producers killed
with `SIGKILL`, lost Redis registrations with a live PG owner, Redis outages,
retry to a confirmed receipt with `drained_at` still null, and suppression after
loss before execution. Native delegation tests retain exact owner/scope checks,
descendant settlement and isolation from another conversation root.

## Coordinated activation and rollback

This is the activation checklist for the prepared combined implementation, not
an assertion that a deployed environment has adopted or verified it.

1. Freeze the exact Core/API/extension/SPA sources and package/image digests.
   Include chat, direct tool/sub-agent, conversation-backed standalone,
   background follow-up and batch child consumers, protected outbox workers,
   and Stop/regeneration/compare owners in the writer inventory. Nested bound
   invocations inherit ownership; genuine no-conversation executions stay out.
2. Qualify the combined schema upgrade on a disposable pre-upgrade database.
   This check is part of the final gate, not a preliminary test rerun.
   Retain existing lease/run/claim/outbox schemas. This writer cut adds private
   JSON metadata, not a table or migration. The paired native cancellation
   migration0317 must precede citation0318 in the composed migration graph;
   API0326/0327 have their own required rollout and writer-drain constraints.
   A source graph check does not establish an executable upgrade.
3. Obtain the concrete release, pin, deployment and migration authorizations.
   Plan a coordinated cutover that stops new ingress and scheduled admissions
   and drains every old API/worker producer before enabling the new writer set.
   Do not run old unfenced direct, child or outbox writers alongside new
   consumers. The Redis bridge below serializes root acquisition only and
   cannot make mixed writers safe; draining happens at the approved cutover,
   after disposable-environment qualification.
4. Inventory pending protected rows before cutover. Preserve malformed, raw
   legacy, stale or revoked rows parked with diagnostics for owner review;
   never attach the current lease, latest run or guessed issuer to old work.
   No deletion, replay, migration apply or tenant-data repair is authorized by
   this runbook. Independently owned accounting rows keep their normal path.
5. Run the single final combined disposable-environment qualification on the
   immutable candidate before cutover. Verify actual direct/standalone ownership, retained
   child wait/resume, normal and failed delayed replay, loser/Stop rejection,
   stale-capture races and exact draft conflicts. Check actual persisted state,
   rollback and absence of forbidden side effects, not source flags or an
   acknowledgement alone. Keep unknown/unverified outcomes visible.
6. Execute the approved coordinated drain and promote only the exact qualified
   package and image through the normal staging deployment path. Run
   the distinct approved live canary journeys and confirm every producer and
   consumer digest;
   record outstanding parked rows and actionable failures. Production remains
   a separate explicitly authorized rollout.

If canary or rollout fails, stop admissions and drain before changing binaries.
Rollback must use a verified fence-compatible build that understands saved
issuers and retained schemas; preserve pending rows, revocations and claim
state. Do not roll back to an unfenced old writer, delete the ledger, reset a
generation or weaken validation to clear errors. If no compatible rollback is
available, keep work paused and repair forward under explicit rollout authority.

## Legacy root-acquisition bridge

Pods built before this contract serialize root turns only through the Redis key
`agentflow_conversation_follow_up_lock:{tenant}:{conversation}` (960 s TTL).
Pods on this contract claim that same key before acquiring the PostgreSQL lease
with a TTL equal to their 60-second database lease. A live owner renews its
Redis token before renewing the database lease. Losing the token revokes the
turn. A crashed current writer leaves at most one lease period on its key. An
older writer retains the TTL it set. A shared healthy Redis bridge coordinates root
acquisition between those versions. When Redis is unavailable a pod continues
under PostgreSQL alone; that fallback does not provide cross-protocol mutual
exclusion with old Redis-only writers. The bridge never replaces the coordinated
all-writer drain required above.

The Redis key claim is removed in the release after every API and worker
replica runs this contract. Before that release ships, confirm no replica runs
an image older than this contract.

## Admission and request coordination

Chat acceptance is serialized in PostgreSQL: `accept_chat_turn` locks the
conversation, refuses another in-flight run, and inserts its accepted run in
that transaction. Failed-turn retry admission uses the same conversation lock.
The Redis conversation preflight provides early conflict responses and also
coordinates with DELETE's cancel/truncate span; it is not the only fence against
concurrent chat acceptance. Do not remove it without replacing that truncation
coordination. Its explicit release follows acceptance, before root-lease waiting.

The message-scoped request lock separately suppresses duplicate requests for
one call identity. The legacy Redis bridge above coordinates old root writers;
the PostgreSQL lease owns generated writes. Goal slot checks defer hidden work
behind an admitted root run. These contracts have different lifetimes and must
not be replaced by a single foreground-run uniqueness rule: direct tool and
sub-agent calls admit distinct run identities before waiting for the root lease,
so multiple queued direct invocations are valid. Existing queued work must keep
its identity, cancellation and lease acquisition behavior.
