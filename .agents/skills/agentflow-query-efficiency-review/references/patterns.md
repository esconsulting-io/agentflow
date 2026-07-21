# Query-Efficiency Patterns

## Review Signals

Search changed code and its callees for:

- loops, comprehensions, `asyncio.gather`, and task creation around awaited helpers;
- `session.execute`, session/context acquisition, `commit`, `flush`, and advisory-lock SQL;
- `list_*`, `get_*`, `load_*`, `resolve_*`, `initialize`, `register`, `sync`, and `ensure_*` helpers called per item;
- S3, HTTP, embeddings, secrets, OAuth installations, and provider availability lookups;
- cache-hit validation and cold/stale initialization paths;
- GET handlers that can write or perform heavyweight initialization.

Use `ast-grep` for structural inspection and `rg` to follow helper definitions and call sites. Inspect the concrete I/O boundary rather than inferring behavior from a helper's name.

## Cost Model

Count application-issued round trips, not just distinct SQL text.

| Shape | Cost | Review outcome |
|---|---:|---|
| One list query plus one child query per row | `1 + N` | N+1 |
| Two enrichment queries per row | `1 + 2N` | N+1 |
| `gather()` around one query per row | `1 + N` | Still N+1; higher pool pressure |
| One shared lookup, then map by key | Constant | Preferred |
| One bounded page query per page | `ceil(N/page_size)` | Usually acceptable when pagination is explicit |
| One unavoidable remote call per unique key with a semaphore | `U` calls, bounded concurrency | Accept only with deduplication and a documented limit |

Include commits, locks, external calls, cache probes, and initialization work in the same model.

## Common Rewrites

### Batch child enrichment

Avoid calling a single-parent helper for every parent. Fetch child rows for all parent IDs once and group them:

```python
rows = await db.list_children_for_parents(parent_ids)
children_by_parent = group_by_parent(rows)
return [serialize(parent, children_by_parent.get(parent.id, [])) for parent in parents]
```

Keep missing keys explicit; do not silently change authorization or default semantics while batching.

### Precompute shared availability

Collect and deduplicate dependency keys across the full result set. Resolve provider, tenant, credential, or integration status once and pass a lookup map into response construction. Do not let serializers reopen sessions.

### Bulk writes atomically

Load existing targets once, compute the desired delta in memory, and apply bulk insert/update/revoke operations in one transaction. Skip unchanged rows using exact comparisons or PostgreSQL `IS DISTINCT FROM` where appropriate.

### Batch advisory locks

Sort and deduplicate lock keys before sending them to PostgreSQL. Acquire the ordered set in one statement, for example through an ordered `unnest` relation. Preserve deterministic ordering to avoid deadlocks; do not parallelize calls on one session.

### Bound remote I/O

When an API has no batch operation:

1. Deduplicate identifiers.
2. Enforce an input/cardinality limit.
3. Use the repository concurrency limit or a smaller justified semaphore.
4. Define timeout, retry, cancellation, and partial-failure behavior.
5. Restore deterministic result ordering.

Concurrency reduces wall time; it does not reduce provider calls or cost.

### Separate reads from initialization

Provide a read-only loader for GET/detail/list paths. Trigger crawl, embedding, index creation, convergence, or repair through startup, explicit mutation, refresh, or a controlled single-flight recovery path.

## Verification Patterns

Prefer assertions shaped like:

- the same bounded SQL count for one item and many items;
- one bulk helper call containing every deduplicated key;
- one transaction and rollback of the full reconciliation on failure;
- no mutation/build helper invoked from a read path;
- remote concurrency never exceeding the configured bound;
- output parity for ordering, missing records, permissions, and tenant scoping.

For PostgreSQL-specific behavior, verify against PostgreSQL. A mocked session can prove orchestration but not lock ordering, `ON CONFLICT`, array binding, or transaction semantics.
