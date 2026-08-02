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
6. stale recovery does not consume failure retry budget;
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
