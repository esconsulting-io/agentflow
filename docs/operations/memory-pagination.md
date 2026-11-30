# Memory management pagination

`GET /api/v1/memories` retains its existing `limit`, `offset`, exact `total`,
visibility filters and ordering: core before archival, user before agent, then
`updated_at DESC, id DESC`. It includes expired archival rows for management.
The response additionally supplies `next_cursor`, a string when another page
exists and `null` at the end. Send it as `after` with the same filters; do not
combine it with a nonzero offset. Cursor pages report offset zero.

The cursor binds the tenant, personal owner, partition and filters. It contains
an ordering position, not authorization; every page independently applies the
normal personal-resource policy and SQL filters. Deleting the anchor does not
invalidate its position. A changed owner, partition or filter returns 422
`memory_invalid`. Never reuse a cursor for a different list.

This is live pagination, not a snapshot. An edit can move a row across the
position and new head rows require a refresh. Consumers deduplicate IDs while
keeping the latest observed value. The SPA memory panel's existing all-memory
loader and SDK `memory.list_all()` follow cursors. SDK `memory.list()` remains a
single-page method returning an array. When talking to older Core without
`next_cursor`, both all-memory consumers retain offset paging. If cursor support
disappears after paging starts, they fail with a retry instruction rather than
silently returning a partial list. No SDK pin or release is changed here.

Migration `0429_memory_management_cursor` creates the owner/partition/order
index concurrently, outside a transaction. It does not rewrite memories. A
populated disposable qualification downgrades/upgrades the actual migration and
checks unchanged source rows. Downgrade drops only this index concurrently;
old readers remain functional on either side. As with other concurrent index
builds, an interrupted deployment requires checking for an invalid index before
retrying the migration; do not stamp past a failed build.

A captured production query at a 1,901-row-deep position over 2,000 owned rows
scanned 2,000 candidates without this index and 99 with it (PostgreSQL chose a
bitmap scan and sort over the remaining suffix). No planner settings were
forced. The exact `total` count still reads eligible owner rows; this change
removes deep offset traversal, not every cardinality-dependent cost. Visibility
and cursor checks use two SQL reads per HTTP page, as before: list and count.
