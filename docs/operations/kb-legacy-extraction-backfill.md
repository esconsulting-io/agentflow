# Legacy knowledge-base extraction backfill

This operator workflow publishes full extracted text for existing indexed files without replacing their chunks,
changing grants, or issuing embedding/LLM requests. It uses existing durable batch jobs/items and storage-write and
object-deletion receipts. No schema migration is required. It does not run automatically at deployment or on reads.

Deploy compatible workers and drain older workers before admitting this new maintenance operation. The operator
needs the installation's existing tenant-database access and S3 read/conditional-PUT permissions; eventual cleanup
uses the existing version/multipart/list/delete permissions. This is an operator command, not an agent capability
or a new customer endpoint. Select the exact tenant using its normal database routing configuration.

## Inventory and admission

Read-only inventory returns opaque document identities, status counts and a bounded keyset cursor. It omits source
names/paths/keys, text and credentials. Repeat with `--after` set to the returned `next_cursor` when non-null.

```bash
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID --limit 100
```

Only documents with one unambiguous retained original, a published SHA256 and processing fingerprint, and (when
managed) indexed custody qualify. Existing extracted text is skipped. Missing/non-SHA historical identity or an
ambiguous/in-flight source is reported, never silently adopted or overwritten. Those sources require a separately
reviewed source re-ingestion/adoption with verified original ownership. Keep the legacy read path until every
required installation/source has been inventoried and migrated; local fixtures do not establish that adoption.

Admit one eligible opaque document ID explicitly, or admit a bounded inventory page.
Concurrent admission deduplicates active jobs under the existing KB publication lock.
Each document retains its independent resumable job and cleanup receipts.

```bash
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID \
  --document-id DOCUMENT_ID --enqueue --confirm-tenant TENANT
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID --job-id JOB_ID
```

To migrate an inventoried KB in bounded pages, use an explicit tenant confirmation:

```bash
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID \
  --enqueue-page --limit 100 --confirm-tenant TENANT
# Continue with --after CURSOR from next_cursor until it is null.
```

Page admission selects at most 100 document identities and commits all admitted
jobs together. Interruption before commit leaves no partial page; repeating a
committed page reuses active jobs. Noneligible documents retain their inventory
reason and receive no job. Admission does not download, parse or publish objects;
normal enabled batch workers execute the durable jobs. Cancellation still uses
the existing per-job cleanup command below. A completed materialization is
additive metadata: old compatible readers can ignore it; it does not rewrite
chunks, embeddings, source ownership or grants. Do not remove published text
objects manually to reverse a deployment.

The status projection shows the durable stage, a content-free error code and pending storage-write count. The worker
extracts through the existing file reader and configured native parser limits. It commits an exact extracted-object
receipt to the pending job item before an immutable conditional PUT. It then verifies the exact stored bytes and
publishes the reference to every current chunk in one short, claim-fenced transaction. That transaction rechecks
KB incarnation, original identity, processing fingerprint and custody generation under normal publication locks.
No database lease is held during S3 or extraction. Read tools still check current principal/assignment/partition
policy before using the newly published text, including after a warm read.

## Interim authorized read reuse

Until each installation has completed inventory and backfill, legacy tool pages and exact citation-viewer ranges
share one per-event-loop single-flight text cache. Each caller still rechecks its current DB authorization and
published source before loading text. The cache binds tenant, KB creation identity, document, original object key,
published SHA256 and source filename; a changed original cannot reuse an old extraction. Failures are not cached.
It stores at most 16 texts of at most one million characters each for 300 seconds. Large or unidentified originals
remain uncached: this bounds worker memory and does not invent immutable identity for historical sources. Modern
published extracted text retains its existing direct verified read path. Cache reuse does not complete durable
migration or justify removing the fallback without installation inventories.

Cold Tool and authorized citation-viewer requests for the same published source
join one in-flight download/extraction. Each reader authorizes independently; an
unauthorized viewer cannot join even while an authorized extraction is pending.
Cancelling one reader does not cancel work needed by another. Local qualification
observes one HEAD/GET/parse across both entry points and subsequent pages. This is
a per-worker/event-loop bound, not a fleet-wide exactly-once guarantee: expiry,
LRU eviction, worker replacement and separate workers may read/parse again.
Persisted `source_text` materialization avoids document parsing on all workers;
its reads still verify the published text object.


## Interruption and retry

Ordinary worker death is recovered through the existing batch processing lease. A known completed PUT can be
verified and published from its checkpoint without re-parsing or re-uploading the original. A source change or
retirement prevents publication; the planned derivative moves to the existing durable object cleanup queue. A full
KB deletion's matching prefix receipt covers it if that KB incarnation was removed. Missing retirement evidence
leaves the job pending for ownership review rather than guessing which bucket incarnation to delete.

Transient failures preserve the stage and defer with bounded exponential delay. A changed parser output that no
longer matches an admitted checkpoint is refused, not overwritten. Empty/oversized/unreadable sources remain
observable through the job error and require repair or explicit cancellation. Do not delete/reset job rows or
edit their checkpoint to force progress.

An interrupted PUT with an unsettled storage-write journal is different from a known completed upload. Publication
waits with `legacy_extraction_upload_outcome_unknown_cancel_and_reconcile`; a later immutable write does not erase
the uncertain writer's journal. Stop/drain the affected writer before claiming that its storage operation is quiescent.

Request cancellation to hand planned object work to a durable cleanup receipt:

```bash
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID \
  --cancel-job JOB_ID --confirm-tenant TENANT
uv run python scripts/backfill_kb_extractions.py --tenant TENANT --kb-id KB_UUID --job-id JOB_ID
```

Generic batch cancellation/deletion cannot discard unfinished backfill receipts. Cancellation completes only the
logical job; its `cleanup_receipt_ids` track physical cleanup. Original files remain retained. If storage intents are
unsettled, use each returned receipt ID with the existing [proof-bound object purge recovery](kb-purge-recovery.md):

```bash
uv run python scripts/recover_kb_purge.py --tenant TENANT --kind objects --deletion-id RECEIPT_UUID
```

That inventory reports exact intent/process identities and digests without object keys. Follow its stop/drain,
storage-quiescence verification and matching-inventory CAS procedure before settling orphan intents. A completed
backfill job with pending storage writes remains protected from deletion. After cleanup is verified, re-inventory
and admit a new extraction generation if still eligible; do not replay a cancelled header.

Published derivatives participate in managed source retirement, chunk deletion and full replacement cleanup.
An extracted object still referenced by another live document is retained. Complete KB deletion continues to use
the existing prefix purge. This workflow preserves the existing attachment, read-page and citation contracts; it
neither migrates attachments nor erases historical conversation evidence.

The local receipt covers disposable PostgreSQL, actual worker dispatch, the SDK request boundary and a terminated
worker process. It is not evidence of hosted inventories, actual AWS permissions, consumer adoption or deployment.
