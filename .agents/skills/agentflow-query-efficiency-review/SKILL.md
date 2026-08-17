---
name: agentflow-query-efficiency-review
description: Prevent and review request-path amplification in AgentFlow. Use when authoring or reviewing endpoints, services, workers, catalog/list operations, database helpers, or integrations that iterate over records; add or change SQL, SQLAlchemy sessions, advisory locks, transactions, caches, asyncio.gather, S3/API/embedding calls, or other I/O; respond to Datadog N+1 findings; or claim a performance fix. Detect N+1 queries, repeated external I/O, mutation-on-read, per-row transactions, unbounded concurrency, and cold-cache fan-out before code is finalized.
---

# AgentFlow Query Efficiency Review

## Objective

Keep database and remote-I/O round trips bounded as result-set size grows. Review both the visible loop and every helper it calls; a helper that opens a session or performs remote I/O is still part of the caller's cost.

Read [patterns.md](references/patterns.md) before reviewing or implementing a change in scope.

## Workflow

### 1. Trace the complete request path

1. Start at every affected endpoint, worker entry point, or startup hook.
2. Follow collection-producing calls and per-item helpers through the database or external-service boundary.
3. Inspect warm, cold, stale-cache, retry, and existing-record paths separately.
4. Include hidden work: session acquisition, authorization, cache validation, object initialization, commits, advisory locks, S3 metadata, API calls, embeddings, and status hydration.

Do not stop at function names that imply batching. Verify the concrete implementation and query shape.

### 2. Build an I/O budget

For each path, state the cost as a formula such as `3 + 2N` SQL statements, `N` commits, or `N` sequential S3 calls. Define every variable and its request-controlled or configured maximum.

Treat these as findings unless the multiplicity is intentionally bounded and justified:

- `await` of a database or remote-I/O helper inside a loop or per-item comprehension.
- `asyncio.gather` over per-item database calls. It overlaps latency but preserves query count and can exhaust the pool.
- One transaction, commit, lock statement, cache validation, or lazy initialization per item.
- Re-reading shared tenant/provider/configuration state for each returned item.
- A GET/list/detail path that builds, crawls, embeds, uploads, migrates, converges, or otherwise mutates state.
- A cache that only moves the fan-out to cold or stale requests.

### 3. Choose the bounded design

Prefer, in order:

1. Reuse an existing bulk helper.
2. Fetch all needed rows in one set-based query using `IN`, `ANY`, `VALUES`, a CTE, a join, or `UPDATE ... FROM`, then group by key in memory.
3. Deduplicate shared dependency/configuration lookups once per request and pass a precomputed map to serializers.
4. Reconcile related writes in one transaction using bulk insert/update/upsert operations.
5. For advisory locks, sort and deduplicate keys and acquire them in one ordered PostgreSQL statement.
6. Use bounded concurrency only for irreducible remote I/O. Deduplicate inputs, apply a semaphore, preserve result ordering, and define partial-failure behavior.

Never share one `AsyncSession` across concurrent tasks. Do not replace an N+1 with unbounded concurrency.

### 4. Protect read semantics

Keep GET and catalog paths read-only. Split load/inspect behavior from initialize/rebuild/converge behavior. If recovery-on-read is an explicit contract, prove it is conditional, single-flight, bounded, observable, and safe under concurrent requests.

### 5. Add scaling-sensitive verification

Test the invariant that I/O count does not grow linearly with returned or submitted item count. Prefer a query/operation-count assertion at `N=1` and a larger `N`; latency-only tests are insufficient.

Also cover:

- empty input, duplicate keys, missing rows, and stable output ordering;
- tenant isolation and authorization equivalence;
- atomic rollback for bulk mutations;
- pool/concurrency bounds for remote fan-out;
- real PostgreSQL behavior for PostgreSQL-specific SQL, locks, concurrency, or upserts.

Do not add a test that merely mirrors implementation details without proving the scaling or semantic invariant.

### 6. Report the result

Before handoff, report:

- affected entry points;
- before and after I/O formulas;
- maximum cardinality and concurrency;
- transaction and read/write behavior;
- tests that prove bounded scaling;
- any remaining intentionally per-item work and why it cannot be batched.

Block PR readiness when an unbounded request-path fan-out remains unexplained or when a claimed batching fix lacks scaling-sensitive verification.

## Coordination

- Use `$agentflow-postgres-review` as well when SQL, SQLAlchemy, migrations, indexes, sessions, tenant routing, or PostgreSQL semantics change.
- Use `$agentflow-fastapi-contracts` as well when endpoint behavior or API contracts change.
- Finish with `$agentflow-code-change-verification`, downscoped only when the change is skill text or metadata.
