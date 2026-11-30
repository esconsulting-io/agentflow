# Processing ownership

## Production failures this suite must prevent

AgentFlow previously represented a batch worker lease in `batch_jobs.metadata.processing_lease_at`. A recovered job could be claimed by worker B while delayed worker A still held only the job ID. Every mutation checked `id + status`, so A could heartbeat, write items, retry, submit to a provider, or terminalize B's attempt. Conversation runs had the same last-writer-wins shape: stale recovery, heartbeats, marker projection, and delayed finalizers could overwrite one another.

The old tests did not exercise either failure. They inspected SQL substrings, preloaded fake session results in the expected order, or asserted mock call counts. All of them remained green when the production ownership predicate, row lock, or terminal compare-and-set was absent.

## Coverage contract

An ownership regression test is useful only when it:

- fails on the unsafe implementation or when the claim predicate or header lock is removed;
- executes the migrated PostgreSQL schema;
- uses separate durable attempts, and separate sessions when ordering concurrent commits matters;
- coordinates concurrency with explicit barriers or committed ordering, not timing sleeps;
- asserts final rows and invariants rather than SQL text, query order, or mock call counts;
- mocks only an external boundary such as a provider API;
- deletes only rows identified by a test-owned unique ID; and
- names the production failure it prevents in its docstring.

Unit tests remain appropriate for pure validation and external wire-format contracts. They are not evidence for transaction, constraint, lock, fencing, recovery, or compare-and-set behavior.

### Deletion rubric

Delete or rewrite a test when its only signal is one of the following:

- SQL substring, clause ordering, number of session calls, commit count, or preloaded fake-result order;
- a mocked method was called with values copied directly from the implementation;
- a branch returns the constant that the mock was configured to return;
- a hand-written fake database accepts operations PostgreSQL would reject;
- internal helper or log wording changes while the durable/user-visible outcome is unchanged; or
- several tests traverse the same flow and differ only in cosmetic fixture values.

Every retained flow test must name its observable owner boundary: provider request, persisted row, emitted event, durable
marker, execution-part status, or public response. A test that claims database behavior must query the resulting row.
Mutation confidence matters more than coverage percentage: removing the production fence, CAS predicate, lock, or terminal
guard must make at least one focused regression fail.

## Tests removed

`test_batch_job_store_queries.py`, `test_recover_stale_async_jobs_bumps_parent.py`, and the rejection-only creation-status test were removed. Their fake sessions encoded implementation query order or preserved a retired parameter; none could observe atomicity or ABA ownership.

Conversation-run tests that pinned an empty update call and marker SQL spelling were also removed. Real database tests now cover heartbeat-versus-recovery, first-terminal-writer wins, delayed completion, and late marker projection.

## Suite-level finding

The repository-wide `pytest --no-cov -q` collection mixes hermetic tests with suites that require a running API,
provider configuration, and tenant databases. In a clean local process it produced those environmental failures and
the custom session banner still printed `All tests passed` before pytest's failure summary. The banner is not a gate,
and an undifferentiated 13,000-test invocation is not reproducible ownership evidence.

CI should expose separate hermetic, database, live-server, and provider shards with explicit prerequisites. The
ownership database shard must fail, rather than skip, when its isolated migrated database is not provisioned. Fixing
the global session banner and broader shard topology is intentionally separate from this ownership change.

## Required database scenarios

The core suite in `tests/integration/test_processing_ownership.py` proves:

1. attempt A expires and is recovered;
2. attempt B receives a different token and monotonic generation;
3. every mutation from A is rejected without changing B;
4. A cannot write an item or counter after B reclaims the job;
5. cancellation revokes a claim before a delayed worker can publish items;
6. non-async lease recovery preserves failure retry budget, while async replay consumes its finite recovery budget;
7. recovery drains a bounded, locked candidate batch;
8. an expired provider handoff is terminally ambiguous, never resubmitted; and
9. claimed creation translates an idempotency race at the storage boundary instead of leaking a driver error.

`tests/integration/test_conversation_run_lifecycle.py` proves:

1. a heartbeat committed after a stale read defeats the stale compare-and-set;
2. the first terminal outcome is immutable;
3. delayed completion cannot overwrite stale recovery; and
4. a late interaction marker can be activated and idempotently resolved without resurrecting its terminal run.

Provider submission has a distinct correctness boundary. Local processing ownership ends only after the provider handoff is committed. If a lease expires while external acceptance is uncertain, recovery terminalizes the job with abandonment reason `provider_submission_outcome_unknown`; it must never requeue and resubmit automatically.

## Running the proof

Point `DATABASE_URL` at an admin-capable PostgreSQL database. The fixture creates a uniquely named `processing-test-*`
database, migrates it to the current head, verifies every test connection uses it, and drops it after the session:

```bash
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres \
PYTHON_DOTENV_DISABLED=1 ENVIRONMENT=dev \
uv run pytest \
  tests/integration/test_processing_ownership.py \
  tests/integration/test_batch_job_deferral.py \
  tests/integration/test_conversation_run_lifecycle.py \
  --no-cov -q
```

CI's serial database shard must run these tests. A skipped result caused by a missing `DATABASE_URL` is not ownership proof.

Migration validation must also start at revision `0168` with representative processing rows. After upgrading, replayable
local items must be queued with completed results preserved, while request-task and provider-ambiguous items must be
terminally failed with matching header counts and no legacy metadata lease keys.

## Deployment gate

Revision `0169` is a whole-service maintenance migration. Stop API processes, workers, schedulers, and any other writer
before applying it; stopping workers alone is insufficient because the old API can still create metadata-only processing
rows. Do not reopen traffic until every process is running code that writes the typed claim contract. The canonical
deployment and rollback contract is in `docs/deployment.md`; this section supplies the revision-specific audit queries.

Drain asynchronous operations, enter maintenance, stop every writer, and then run this preflight against the quiescent
database. Every invalid retry row and every processing async row is a deployment blocker:

```sql
SELECT id, metadata->'failed_attempts' AS failed_attempts
FROM batch_jobs
WHERE metadata ? 'failed_attempts'
  AND NOT CASE
    WHEN jsonb_typeof(metadata->'failed_attempts') IN ('number', 'string')
      AND (metadata->>'failed_attempts') ~ '^[0-9]+$'
      THEN (metadata->>'failed_attempts')::numeric <= 2147483647
    ELSE false
  END;

SELECT metadata->>'operation' AS operation, COUNT(*)
FROM batch_jobs
WHERE status = 'processing'
  AND metadata->>'operation' IN (
    'child_message_wake', 'sub_agent_async', 'tool_async', 'goal_check_now',
    'goal_continuation_follow_up', 'goal_progress_follow_up', 'goal_start_follow_up',
    'goal_checkpoint_after_run', 'goal_timer', 'goal_system_recheck'
  )
GROUP BY metadata->>'operation';
```

Expected result for both queries: zero rows. Never requeue an operation whose external outcome is uncertain.

After migration and before reopening traffic, all four checks must return zero:

```sql
SELECT COUNT(*) FROM batch_jobs
WHERE metadata ? 'processing_lease_at' OR metadata ? 'failed_attempts';

SELECT COUNT(*) FROM batch_jobs
WHERE status = 'processing'
  AND (claim_token IS NULL OR claim_started_at IS NULL OR claim_owner_id IS NULL
       OR lease_expires_at IS NULL OR heartbeat_at IS NULL);

SELECT COUNT(*) FROM batch_jobs
WHERE status <> 'processing'
  AND (claim_token IS NOT NULL OR claim_started_at IS NOT NULL
       OR lease_expires_at IS NOT NULL OR heartbeat_at IS NOT NULL);

SELECT COUNT(*)
FROM batch_jobs AS job
WHERE job.status IN ('completed', 'failed', 'cancelled')
  AND job.abandonment_reason IN ('claim_fencing_deployment', 'provider_submission_outcome_unknown')
  AND job.processed_items <> (
    SELECT COUNT(*) FROM batch_job_items AS item
    WHERE item.job_id = job.id AND item.status <> 'pending'
  );
```

Downgrade and rollback to an older image are intentionally unsupported after the revision is applied. Keep writers stopped
and recover with a forward fix, or restore both the pre-migration database backup and its matching older image. Before
deployment, record batch-job counts by status and measure migration time on representative cardinality because the backfill,
constraints, and transactional partial-index creation lock `batch_jobs` during the maintenance window.

## Known follow-ups

- Return conversation-run CAS rows directly from `UPDATE ... RETURNING` to avoid the post-commit read. This is a hot-path
  efficiency improvement, not a correctness gap in the compare-and-set predicate.
- Replace full item-count reconciliation after every result page with an idempotent set-based transition count. A naive
  increment is unsafe on retries; the current count query is correct but can become quadratic for very large jobs.
- Give submitted provider polling its own due time, short poll claim, and transient-error backoff. Provider polling has a
  different authority boundary from local execution and should not be folded into the local processing state machine.

## Goal contention and stale replay budgets

A goal continuation, goal start, progress reassessment, or artifact-triggered goal follow-up that meets another active
conversation run returns its claimed job to `queued` with `defer_processing_job`. This transition is claim-fenced and does
not increment `failed_attempts`: ordinary foreground activity must not permanently block a goal after a few polls.

A processor that cannot acquire its claim propagates the failure to `BatchJobWorker`. The worker records failure only for
the exact queued generation it dispatched. A runner closes and deregisters before propagating a claim failure. These rules
prevent invalid queued work from being silently redispatched on every poll while preserving a newer claimant's ownership.

Expired async processing leases consume the existing `failed_attempts` budget. `ASYNC_STALE_RECOVERY_MAX_ATTEMPTS` is a
positive integer (default `3`). Unfinished work is requeued only while that budget remains; exhaustion terminalizes it as
`failed` with `abandonment_reason=stale_recovery_exhausted`. The terminal state and claim retirement are recorded in the
same recovery transaction. Persisted completed/failed/cancelled item results take precedence over replay exhaustion.

This bounds repeated work across crashes. Tools with external side effects still need idempotency keys for safe replay.
The processing-ownership integration suite verifies repeated lease expiry, old-claim rejection, and preservation of a
committed result at the replay limit against disposable migrated PostgreSQL databases.

On graceful worker shutdown, cancellation first unwinds the producer and its heartbeat. The dispatch supervisor then expires only the exact next claim generation owned by its process, leaving durable results intact for normal recovery. Completed items win over replay, and unfinished async work uses the finite stale-recovery budget. Shutdown waits for a bounded interval; a producer still cleaning up retains its lease until it stops, avoiding concurrent takeover while side effects may still be running. Database failure retains ordinary lease-expiry recovery.

Queued batch completions and external-provider submissions share the existing bounded background capacity with async jobs. A tenant poll only prepares and dispatches them; it does not await a long completion. Capacity exhaustion leaves the job queued for a later fair poll. Completion metrics are recorded when the actual processor returns, and supervisor failures remain fenced to the observed queued generation. Submitted-provider polling keeps its existing polling lane.


A yielded background goal or artifact follow-up keeps its stable hidden seed and settles its interrupted run as
cancelled. Recovery creates a new root call and run, linked through `message_id` to that seed; terminal runs are never
resurrected. Completion detection includes every attempt for the seed, so replay after success skips the model and returns
the successful root identity. Goal wake budgets count distinct logical seeds rather than recovery attempts. A pending
attempt retains the open-message slot and defers its peers.

Transient database capacity failure before a worker claim leaves the job queued. An exact queued-generation update sets
`run_after` without spending failed attempts or changing items; a newer claim cannot be deferred by a stale supervisor.
If admission also refuses that update, the supervised task retains a cancellable bounded cooldown before releasing its
slot. Invalid persisted requests still fail at their observed queued generation.

Root fallback cancellation and raised-error transcript markers now commit through
protected text outbox intents with deterministic conversation/call/status part
IDs. Failed writes retain their original payload for replay; enqueue failure is
not silently acknowledged as a terminal event. Existing durable streamed-message
states keep their own terminal checkpoint path.

Cancellation does not grant a general producer seal. Only an already-admitted
root cancellation-marker target can replay against its durable cancelled run,
without overriding response revocation. Tenant, actor, run, generation and target bindings
still match; the mutation must be an empty cancelled agent-text part with the
exact root lineage and cancellation metadata. Ordinary text stays forbidden after
revocation. Changed marker payloads are parked without creating a part. No live
root authority is installed during replay, and a lost owner cannot register a
new marker.

All executable and outbox readers must support the marker contract before
claiming fleet durability. Older text handlers discard empty markers and older
writer guards reject cancelled-run replay; do not treat mixed-worker deployment
as locally qualified. The focused PostgreSQL scenarios cover run terminalization and root release
before replay, plus explicit response revocation and tampered-payload refusal.
Ordinary and forced final answers require successful text and reasoning persistence before the run reports completion.
A final checkpoint failure preserves the original streamed row and reports failure rather than silently converting it
into a successful run. Finalization waits for sibling transcript writes to settle before propagating an error, keeping
the writer owned while a surviving write finishes. A reasoning summary that arrives only with the terminal payload
receives its own owned sequence; it does not borrow the preceding text sequence or invent zero. An accepted provider
charge remains recorded even when transcript finalization fails, and storage failure never retries that provider call.

Pre-tool text and reasoning use the same required, drained write policy before a tool body can start. A failed
pre-tool checkpoint fails the run, preserves its partial row and accepted provider charge, and starts no tool effect.
This moves the existing write latency before dispatch without adding writes. Structured pre-tool prose keeps its
existing internal-only policy. Terminal-only pre-tool summaries receive an owned sequence, and root/delegated history
attach a summary after text to that same tool round rather than a later answer.

Frequent streaming checkpoints remain best-effort until their required flush. Historical queued reasoning fallback
readers remain compatible; this does not claim a uniform transaction over every transcript part.

## Root sequence ranges

Prepared chat input carries both its initial response sequence and the exclusive
end of its reserved block through stream/nonstream, direct-tool, direct-subagent and compare
entrypoints. A fresh user part occupies the first slot; a failed-turn retry keeps
its original user part and owns a new full response block. Compare alternatives
carry independent ends rather than inheriting an unbounded counter. Child
dispatch still adopts a fresh owned range through the existing reservation API.

`ExecutionContext.next_seq()` refuses the exclusive end with `SeqBlockExhausted`;
it cannot silently write into another reservation. Canonical asynchronous producer
boundaries replenish the owned range before it falls below half a default block:
model chunks, executable events, tool results/progress, sub-agent progress and
executor phases. Concurrent refills share one context lock; a delayed reservation
cannot move the parent counter behind a newer child adoption. A paused downstream
consumer does not prevent the tool worker from replenishing its own range.

Reservations still use the normal fenced PostgreSQL allocator, in blocks rather
than per delta. Allocation failure closes the partial operation with an error;
it does not replay its side effects. The synchronous event/trace builders retain
the strict bound: an extension emitting more than the remaining reserve in one
synchronous burst, without crossing an asynchronous producer boundary, fails
closed. Ephemeral event order still shares the durable sequence namespace.

## Prepared model-turn inputs

`Agent.run()` is the execution entrypoint. A programmatic run without a supplied
runtime context constructs an explicit direct context with memory disabled before
preparation. `_prepare_run`, `_process_chat_turn` and `chat` require that context;
the latter two also require the prepared system-message and tool lists. Neither
model-turn layer rebuilds prompts or reselects tools. An explicit empty list stays
empty. Per-call generation overrides and response-chain state remain optional.
Low-level callers and overrides must honor this prepared-input contract; tests
that isolate one model turn prepare their own inputs outside the production path.

## Run state authority

The caller's `RuntimeContext` is reusable input. Preparation resolves memory and
retrieval policy into a run-owned copy before prompt/tool preparation; model
turns consume that resolved context instead of rewriting it each turn. Prepared
prompt inputs are stable during the run, while run-owned timings and other
diagnostics may accumulate. This is not a claim that the entire context is frozen.

`ExecutionContext` owns live execution coordinates, cancellation, event sequences
and transcript state. `_RunState` owns the prepared collaborators and mutable turn
state; `ToolRuntimeContext` is the explicit projection passed into a tool.
ContextVar bindings remain for identity and existing scoped integrations; child
task writes are not an authoritative channel back to a parent. The current runner
and these distinct carriers remain in place.

The response-guardrail retry limit lives only in `TurnBudget`. The constructor's
`max_response_guardrail_retries` input initializes that budget and is not a second
mutable runtime field. Resume restores the same budget/checkpoint format, and
both ordinary assessment and forced-final admission read its limit. Consecutive
empty/stream retries, total stream retries, generation repairs and the persisted
forced-final cap retain their separate meanings. No new global model-call cap,
per-agent retry configuration or productive-turn accounting protocol is implied.

The resumable SSE journal has its own `event_seq`/`sse_id` cursor, but it still
requires every executable `Event` to carry its producer `seq`. The SPA uses that
producer sequence to order timeline events and anchor text containers by their
first chunk. Removing delta sequences, or substituting the journal counter for
the conversation order, is therefore not a compatible local optimization.
Separating these namespaces needs an explicit reader/SDK contract migration;
the current bounded block rollover is retained.


Foreground approval continuations keep the root writer as the persistence owner;
the batch claim is a scheduling fence, not a second writer identity. A linked
later approval can park only under the predecessor's exact claim generation
and positive model-dispatch checkpoint. Its parked successor prevents the old
job from terminalizing the shared run. See the activation and recovery contract
in [async execution](async-execution.md#sequential-foreground-approval-handoff).
