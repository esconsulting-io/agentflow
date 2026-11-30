# Conversation recovery reads

The snapshot stream still sends a complete current snapshot on connect/reconnect,
including when a client supplies an older cursor. Later `conversation_update`
events retain the existing delta contract. No client upgrade is required.

Migration `0409_conversation_recovery_changes` adds one latest-change identity per
conversation part and execution metric, retained as a tombstone after deletion.
Migration 0421 extends the same index to run lifecycle identities.
Database triggers cover inserts, edits, replacement, moves and deletes, including
older application writers and direct SQL. They store no transcript or credential
material. Conversation deletion cascades the index; retained execution metrics
continue to follow their existing `SET NULL` policy.

Each connection retains its own raw source rows and PostgreSQL snapshot, bound to
its database instance, actual database name and conversation. Updates read only
changed part/metric/run bodies in a repeatable-read transaction. A full transaction ID
and the preceding PostgreSQL snapshot's active-transaction set account for writes
that commit out of order. A monotonically increasing sequence or maximum observed
transaction ID alone would miss such commits. Savepoints use the top-level full
transaction ID, and rolled-back changes remain invisible.

The active-transaction branch uses an ordered, parameterized unit range on the
covering index. This avoids a hash-join history scan when almost all preexisting
identities share the migration transaction ID. Changed-ID body reads bind arrays,
so their parameter count does not grow with the number of changed rows.

Access is rechecked before an update. Citations, warnings, attachments, markers
and bounded lifecycle reads remain fresh. Privacy and approval controls are
reused only under the complete dependency checks described below. Trace payload sidecar identities are read in full initially and then only for changed
part identities. Migration 0417 tracks their independent link changes in the same
transactional index, including deletion; this does not depend on a timestamp or a
transcript-body change. Private source state
is excluded from signatures and every public payload; it is not persisted or
shared between subscribers. Metric-only changes now cause a recovery refresh even
when conversation replay/version fields did not change.

## Rollout and rollback

Apply 0409 before running the new reader. The migration excludes writers while
seeding narrow row identities and installing triggers. Existing rows must be
seeded before updates resume: ordinary conflict updates then avoid a new parent
foreign-key lock and preserve existing parent/part writer ordering. Schedule this
bounded write pause using the installation's migration timeout/maintenance policy;
a large installation's migration duration has not been measured locally.

The migration adds one indexed row per source identity and one conflict update
per source write. Tombstones are bounded by the conversation's historical source
identities, rather than update count. Use normal vacuum/index monitoring for hot
streaming conversations. Runtime roles require the same table privileges as other
application tables. Old binaries can continue writing under the new triggers.
To roll back, restore the old reader before removing the new index table/triggers;
no customer data rewrite is needed.

## Qualification and remaining scaling

Named disposable PostgreSQL regressions protect old-turn content edits, late
receipts, independent trace-sidecar changes, reverse commit order, savepoint
rollback, replacement/deletion, viewer revocation and writer lock ordering.
A populated upgrade preserves 10,001 source identities and original content hashes,
with ORM/DDL parity. Its measured unchanged index probe uses two index-only scans
and takes 0.012 ms locally; this is a fixture measurement, not a fleet latency SLA.

For an edit in a 200-message, 3 KiB-per-message history, the production stream
reads one changed part body (18 bytes). Forcing full reloads makes the same
regression fail with 201 rows and 611,346 bytes. This measures part-body transfer,
not all SQL traffic or total request latency.

The active final-turn optimization below removes historical message-body work
from the common update path. Initial/reconnect snapshots intentionally remain
complete. No claim of constant total per-update cost or production rollout is made.

## Active final-turn projection

On changed snapshots, an unambiguous final root turn can reuse this connection's
previously projected prefix. The reader still resolves fresh viewer access, conversation metadata, attachment
metadata, bounded run lifecycle state and budget warnings. Privacy and approval
controls use the exact dependency invalidation described below. Any change to those projection controls, metric identities,
trace identities, older part identities, or the final root/user boundary uses the
full projection. Compare variants, background tails and other active historical
executions also use the full path. This is an optimization of the existing legacy
snapshot stream; `runs.events` and the HTTP/SSE wire contract are unchanged.

For the eligible case, citation expansion, redaction, timeline construction and
message/delta signatures operate on the final turn. Trace hydration compares
exact per-part content hashes and decompresses only changed sidecars. Initial and
reconnect snapshots, old-turn edits and ambiguous state intentionally remain full.
No process-wide result cache or cross-viewer projected state is introduced.

Migration `0417_recovery_trace_changes`, after `0416_lab_source_changes`, tracks
independent sidecar link insert/update/delete in the existing recovery index.
It adds a trigger without rewriting existing rows. Its DDL briefly locks the
sidecar table; use the normal migration lock/statement timeout policy. Old writers
benefit from the trigger. Own-transaction sidecar writes notify subscribers only
after commit; supplied-session writers retain caller-owned commit/notification.
Identical hash writes neither change the recovery index nor send an extra wake.
Deleting a part cascades its sidecar link while the existing primary-part trigger
records the deletion. Roll back the reader before dropping this trigger; the
original sidecar/blob data is unchanged.

Disposable PostgreSQL and Redis qualification used two active subscribers at
20 and 200 historical turns (63 and 603 total parts), each with compressed
historical sidecars. A final-turn edit projected 3 parts per subscriber, read zero
historical compressed payload rows/bytes and computed zero historical message
signatures. With 0417 installed, subsequent sidecar identity reads also bind only
changed part IDs: both cardinalities transfer zero historical hash rows. Actual
EXPLAIN ANALYZE measurements verify that this final-turn edit examines zero
historical sidecar rows, rather than merely filtering them after transfer. Each delta matched a fresh authoritative full projection. Disabling
the optimization in memory failed the cardinality assertion (63 versus 3 parts).
Separate checks cover independent sidecar delivery, no-op writes, link deletion,
parent cascade, ordinary primary-part wake, historical artifact visibility changes
and live viewer revocation. These are local correctness/work-count measurements,
not fleet latency or deployment evidence.

The original short-term recommendation is implemented: change-token lookup is a
required database method, and changed snapshots deliver sequence-based deltas.
The common final-turn path no longer reloads, expands, projects, decompresses or
signs historical message bodies. The legacy stream still retains source/reference
copies and sorting, cursor scans, current active-marker reads and per-connection
history. Initial/reconnect transfer and safety-triggered full projection remain
proportional to history. These residual costs prevent a constant-total-work claim;
replacing this compatibility snapshot protocol is distinct from the existing
canonical run-event transport.

The bounded sidecar read needs 0417 before reader rollout; 0409 alone does not
record independent link writes. Old writers remain covered by its trigger. No
additional migration or client contract change is needed. Retained source maps
are still copied and compared in memory, so this removes a database read scaling
term without claiming constant total CPU or memory. The later artifact-control
feed supplies complete privacy/approval invalidation. Attachment reads remain
fresh because their dependencies are not part of this feed.

## Historical run metadata

Migration `0421_conversation_run_recovery_changes`, after 0420, extends the
existing recovery kind CHECK and installs the existing transactional change
trigger on `conversation_runs`. It seeds one identity per existing run while
excluding conversation/run writers, preventing a first-update parent FK lock
from reversing the normal writer order. Schedule this write pause with the
migration lock/statement timeout policy. It changes no source run rows or
financial state. Tombstones remain bounded by historical run identities and
cascade with conversation deletion.

The first connection snapshot still loads every run required for historical
message identity and guardrail projection. Later snapshots read only changed
run rows by a bound ID array, and remove deleted/moved identities from that
connection's source map. Exact transaction-snapshot visibility protects slow
commits and savepoint rollback. The existing recent-run/open-run display and
stale-settlement checks remain freshly queried with their existing caps; no
lifecycle checks are replaced by cached state. A historical run metadata edit
invalidates the projection controls and rebuilds the relevant public history.

With 20 and 200 completed historical runs (63 and 603 parts), two subscribers'
final-turn updates transfer 40 and 200 run rows respectively, entirely from the
existing recent-display queries capped at 100 per subscriber. They read zero
historical run rows for timeline hydration. Restoring the full historical read
makes the 20-run regression fail with 80 rows instead of 40. A separate populated
upgrade preserves source row hashes/xmin and qualifies late reverse-order run
commits, rollback, deletion, and corrected historical assistant agent identity.
These fixture counts are not fleet latency or throughput measurements.

Apply 0421 before this reader. Old readers ignore the additional change kind and
continue their existing full run reads; old writers are covered by the trigger.
Roll back the reader before downgrading 0421. Downgrade removes only the run
trigger/derived identities and restores the old CHECK; original lifecycle rows
remain. Run maps, ordering and public signatures still cost CPU proportional to
retained history, even though their unchanged historical bodies no longer cross
the database boundary on every tail update. Independent attachment and marker reads still require fresh authoritative state.

## Privacy, approval controls and indexed probes

Migration `0423_artifact_control_recovery`, after
`0422_foreground_step_recovery`, adds artifact-instance identities to the same
transactional change index. It seeds existing identities under a conversation/
artifact writer lock, then records insert/update/delete/move with the existing
trigger. It stores only identity and transaction information, never artifact
content, credentials or an approval preview. Apply it before this reader;
restore the old reader before downgrade. Downgrade removes only derived artifact
identities and its trigger, preserving artifact content, state and grants.

For the exact preceding connection source and viewer, the reader may reuse its
privacy and approval controls when no artifact identity changed and no changed
raw part altered their dependencies: part type, call ancestry, input/output, or
extra metadata. Content/status-only text edits skip the recursive historical
privacy JSON query and approval lookup. New/deleted parts, dependency changes,
independent artifact state changes, or unknown preceding state resolve controls
fresh. Complete transaction visibility, rather than a wall-clock watermark,
protects late artifact commits and rollback. Access grants are never cached.
Attachment reads remain fresh and retain their existing cap of 100.

After a subscriber has an established recovery source, changed-token refreshes
build the cursor from that exact source without a preliminary full-history SQL
statistics query. This includes parent-only changes such as title updates.
Bounded lifecycle reaping/settlement still runs before source capture. First or
unbound construction retains its full probe; unchanged tokens retain their cheap
wait path. Access is rechecked before every changed snapshot.

At both 63 and 603 parts, two real PostgreSQL/Redis subscribers' final-turn text
updates perform zero historical privacy/approval reads and zero historical SQL
statistics queries, in addition to the earlier sidecar and run improvements.
Separate populated-upgrade checks preserve artifact hashes and row versions;
an actual late approval decision updates its public approved status and wait
timing, rollback preserves the decision, deletion invalidates it, and changed
part metadata refreshes the approval predicate. Independent historical draft
visibility changes work without a parent activity bump. Viewer revocation still
closes the stream. Suppressing artifact change identities in memory makes the
late-decision check retain pending status and fail. No hosted deployment or
constant-total-CPU claim follows from these local checks.

## Scoped run ordering

`0424_conversation_run_recovery_index`, after 0423, concurrently adds
`(conversation_id, updated_at DESC, id DESC)` to `conversation_runs`. It supports
both the existing recent-display ordering and the change token's run clock
without changing timestamp or token semantics. The global updated-at index stays
for other consumers. This adds one B-tree's write maintenance per run mutation;
monitor index build I/O and normal vacuum. Downgrade concurrently drops only this
index, and old readers/writers remain compatible.

In a disposable fixture with 200 target runs and 5,000 newer runs belonging to
another conversation, the actual clock plan previously filtered 5,000 unrelated
rows through the global index (116 shared blocks, 0.240 ms). The scoped plan reads
one index-only row (4 blocks, 0.017 ms). The production recent-list statement
previously read and sorted 200 rows to return 100; its scoped plan reads 100
ordered rows (0.053 to 0.021 ms). No planner hints were used. These local timings
are not a production latency or capacity guarantee.

## Private payload reuse and residual costs

Eligible final-turn refreshes also reuse the already serialized private part
prefix. At both 63 and 603 parts, two subscribers build six private part payloads
(three per final turn), rather than rebuilding the entire prefix. The 603-part
fixture previously built 1,206 dictionaries. This changes no public payload and
keeps old-turn, visibility, ancestry and independent sidecar invalidation paths.

Initial/full resume and ambiguous or historical edits intentionally reconstruct
complete history. The legacy snapshot protocol retains ordered source maps,
shallow prefix/reference copies and cursor scans in memory; it does not provide
constant total CPU per update. Active markers remain a full current list and run
display remains capped at 100; those public metadata contracts are preserved.
Canonical `runs.events` remains the event transport for incremental execution.
