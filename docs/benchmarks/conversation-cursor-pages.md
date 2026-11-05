# Conversation cursor pages at one million rows

Measured November 2, 2026, against this PR's ES-389 implementation on top of ES-388 commit
`42195cf3fd0ac0bab2760930a076bb4fdebe4d2e`. PostgreSQL 16 in `pgvector/pgvector:pg16`, Docker on macOS ARM64,
Python 3.11.15. These are local PostgreSQL/service measurements, not deployed HTTP latency.

The fixture owns a freshly migrated, disposable tenant database with 1,000,000 conversations across 1,000 accounts.
HQ visibility includes 128 child accounts. Four conversations share each activity timestamp. There are 310,000 runs
and 220,000 messages, including six first/deep-page winners with 10,000 old runs and 20,000 messages each.
Feedback is sparse across the tenant; the skewed histories include both ratings.

Each case measures twenty cold and twenty warm complete page reads with limit 50, including the three SQL statements
for page access, combined run/feedback/active summaries, and attention flags. Cold means PostgreSQL shared buffers
were emptied by restarting the dedicated container before each sample. The operating-system filesystem cache was
not flushed. Warm measurements repeat the same request without restarting. Neither mode includes container restart time.
The deep cursor starts around the 800,000th conversation in ascending fixture order; queries seek directly to it.

| Scope | Cursor | Cold p95 ms | Warm p95 ms | Page rows | Page read / hit blocks | Summary rows | Summary read / hit blocks |
|---|---|---:|---:|---:|---:|---:|---:|
| tenant | first | 11.73 | 5.70 | 53 | 7 / 7 | 50 | 12 / 695 |
| tenant | deep | 12.70 | 5.43 | 57 | 5 / 9 | 50 | 12 / 692 |
| account | first | 13.48 | 6.06 | 51 | 54 / 0 | 50 | 12 / 695 |
| account | deep | 12.77 | 7.37 | 51 | 54 / 0 | 50 | 12 / 692 |
| hq | first | 21.20 | 13.60 | 6579 | 144 / 451 | 50 | 8 / 699 |
| hq | deep | 20.68 | 12.48 | 6579 | 209 / 450 | 50 | 8 / 696 |

Rows are the sum of PostgreSQL's reported relation rows plus rows removed by filters, multiplied by loops.
PostgreSQL rounds per-loop rows; this is plan evidence, not an exact physical tuple counter. Buffers come from
the root node of each EXPLAIN. Full SQL, raw samples, cold/warm `EXPLAIN (ANALYZE, BUFFERS)` JSON trees and forced
generic summary plans are retained in [the compressed report](conversation-cursor-pages.json.gz).

Tenant reads use an ordered activity index (PostgreSQL may select the older timestamp index with a bounded
incremental sort). Account reads use `idx_conversations_partition_cursor`. HQ reads take at most 51 candidates
per child through that index and merge at most 6,528 candidates, then load only the 51 winners.
No case counts the tenant or sorts its full conversation set.

The combined summary statement limits latest-run and active-run probes to one result, and probes each feedback
rating independently. It receives only the 50 returned IDs, excluding the lookahead row. Both custom and forced
generic plans use the latest-run, sparse active-run and visible-feedback indexes; they do not scan old histories
or hash the tenant's feedback. Fixed visibility predicates remain SQL literals so generic plans can use partial indexes.

The endpoint adds one caller-grant read and one caller-read-state read when a viewer exists, and one metadata
lookup for an agent filter: at most six data statements on one connection, independent of page size. Selected-scope
resolution remains ES-388's separately authorized provider work. Tests at sizes 1 and 50 protect the connection and
statement budget. The optional `message_count` is null on cursor pages; producing it would count message history.
Other list/count endpoints retain their contracts.

Reproduce with the setup documented in `tests/performance/test_tenant_conversation_pages.py` and run:

```sh
uv run pytest tests/performance/test_tenant_conversation_pages.py -q
```

The fixture creates and removes its tenant database. Remove the dedicated Docker container afterward.

The concurrent index migration can resume after partial completion. Valid indexes on the expected table are
retained; invalid indexes left by interrupted builds are dropped concurrently and rebuilt. PostgreSQL tests
exercise a failure after two committed builds, a real failed concurrent unique build, and a read-only retry after
completion. A same-named index on an unexpected table fails closed.

The breaking backend contract must not be deployed ahead of compatible consumers: coordinate ES-390 (SDK) and
ES-393 (existing callers) with this release. Roll back matching backend and consumer versions together; retain the
additive indexes. ES-388 remains an unmerged prerequisite, and neither PR is merged or deployed by this work.
