# Knowledge-base deletion and purge recovery

Deleting a KB commits removal of its database content and access bindings together with a durable deletion receipt
and a `kb_purge` batch job. HTTP 204 acknowledges that committed logical deletion. `X-KB-Deletion-ID` identifies the
receipt. `GET /api/v1/knowledge-bases/deletions/{deletion_id}` returns completion, attempts, pending storage operation
count and a stable failure code to the requester or a signed same-tenant admin. It never returns source paths,
object keys, credentials or document contents. Unknown/unauthorized receipt IDs return 404.

The worker waits for every registered storage operation to settle, then purges the tenant bucket's exact UUID
prefix: current objects, revisions, delete markers and unfinished multipart uploads. It verifies the prefix is empty
before recording completion. Partial deletion, denied permissions and tracked local cleanup failures retain the
receipt and requeue the job. Cleanup is idempotent. Purge jobs cannot be cancelled, and a pending receipt prevents
job deletion or recreation of that KB ID. No database lease is held during SDK I/O. New writes to a removed KB are
rejected; entity writers also bind to the captured KB creation identity, preventing stale runtime reuse.

Completion covers the tenant database, the configured tenant bucket prefix and worker-visible tracked local staging.
It does not certify destruction of backups, bucket replication destinations, unmanaged exports, or filesystem copies
on other hosts. Verify deployment staging volume topology; Compose uses a named `/app/uploads` volume. A distributed
installation must share staging or separately verify cleanup on each writer instance. Do not interpret an absent path
on one host as proof about another host.

## Deployment and storage requirements

Migration 0389 is additive and independent of the budget cutover in 0388. **Stop and drain all legacy KB storage
writers before activating the new application workers**: old processes do not register intents and cannot participate
in the deletion barrier. Inspect the installation's actual APIs, background workers, extension writers and mounted
staging volumes. Upgrade the schema, deploy all participating writers/workers, verify their build identity and normal
upload/delete behavior, then resume KB mutations. No hosted installation inventory or rollout has been performed by
this change. Rollback to legacy writers requires pausing mutations and finishing/reconciling every pending receipt;
the migration refuses downgrade while receipts or storage intents remain pending.

The purge worker needs the general-purpose bucket APIs for ListBucket, ListBucketVersions,
ListBucketMultipartUploads, ListMultipartUploadParts, AbortMultipartUpload, DeleteObject and DeleteObjectVersion.
Version retention policies, Object Lock and denied permissions can deliberately prevent physical completion: the
receipt remains pending. S3-compatible endpoints must support and qualify these APIs. Directory buckets are not
qualified by this implementation. Bucket versioning is not disabled or changed.

## Orphan operation recovery

An interrupted SDK request can have an uncertain outcome. A process crash deliberately leaves its durable intent
pending; age, an expired job lease or a missing PID never proves that the storage request cannot finish later.
There is no automatic expiry. Run these commands only with the installation's approved database operator authority
and an explicit tenant. The default operation is read-only:

```bash
uv run python scripts/recover_kb_purge.py --tenant TENANT --deletion-id DELETION_UUID > inventory.json
```

The inventory contains operation IDs, opaque object-key hashes and exact writer process UUID/instance/PID/start/job
metadata. It does not emit keys or source/credential values. Preserve it privately as an operator record.

1. Match every listed process UUID, instance and start time to its actual deployment process. Stop/drain those exact
   API/worker instances and verify their SDK/transfer activity has ended. A recycled PID is insufficient evidence.
2. Verify outstanding storage requests cannot later write to the retired prefix, using the installation's storage
   transport/provider evidence. Process exit alone is insufficient. If that cannot be established, leave the receipt
   pending and escalate to the storage operator; do not guess a delay.
3. For a crashed purge worker, allow the normal batch worker to recover the expired processing lease to `queued`.
   Reconciliation refuses an active processing job. Inspect a fresh inventory after recovery.
4. Record hashes of the external stop/drain receipts, storage quiescence receipt and operator change record. Create
   `verification.json` using the exact tenant/deletion UUID and `inventory_sha256` from the fresh inventory:

```json
{
  "tenant": "TENANT",
  "deletion_id": "DELETION_UUID",
  "inventory_sha256": "64_HEX_FROM_INVENTORY",
  "writers": [
    {"writer_process_id": "PROCESS_UUID_FROM_INVENTORY", "stop_drain_receipt_sha256": "64_HEX_EXTERNAL_RECEIPT"}
  ],
  "storage_requests_quiescent": true,
  "storage_quiescence_receipt_sha256": "64_HEX_EXTERNAL_RECEIPT",
  "operator_record_sha256": "64_HEX_OPERATOR_CHANGE_RECORD"
}
```

Include every distinct writer exactly once. These are attestations backed by external operator evidence, not proof
the program can independently derive from a PID. The mutation requires exact tenant confirmation:

```bash
uv run python scripts/recover_kb_purge.py --tenant TENANT --deletion-id DELETION_UUID \
  --verification verification.json --confirm-tenant TENANT
```

The command locks the queued job and current intent set, rejects a live KB, changed inventory, missing writers or a
tenant mismatch, records the verification digest and releases only the inspected intents. A changed inventory requires
inspection and a new verification record. It wakes the existing purge job; it does not mark physical cleanup complete.
Poll the public receipt or repeat the read-only inventory until `completed_at` is populated. Repeating a stale mutation
is refused; a fresh inventory is always safe. Retain the external receipts alongside the durable verification digest.

## Removing individual originals and legacy rebuild orphans

Migration `0404_kb_object_deletion_receipts` adds independent exact-key receipts and `kb_object_purge` jobs.
Source retirement and successful replacement commit the receipt with the source tombstone and chunk mutation.
Legacy chunk deletion and full rebuild capture outgoing keys before rows disappear, in the same transaction.
A queue admission failure rolls the data mutation back. Keys still referenced by a live source or another
published document are retained. Receipts contain at most 1,000 originals; larger cleanups create bounded batches.

`DELETE /api/v1/knowledge-bases/{id}/sources/{document_id}` still returns 204 for committed logical retirement.
`X-KB-Object-Deletion-Id` identifies its pending cleanup receipt. The object can remain in storage until the
worker completes. The worker deletes only those originals, their checksum-bound slide archives, revisions,
delete markers and multipart uploads. Other originals and similarly named neighboring files remain intact.
S3 partial errors and denied permissions retain pending work and a stable error code; they cannot become success.

Pending receipts block puts and source/index publication for the exact originals and known slide derivatives.
Unrelated new uploads remain available. Completion releases this storage fence, so a legitimate later generic
put can reuse a key; managed source custody independently retains its existing immutable-key uniqueness contract.
A replay of a completed receipt performs no further SDK deletion. A verified whole-KB purge also completes its
outstanding object receipts. Cleanup jobs cannot be cancelled or deleted while their receipts are pending.

The worker records short durable activity intents and releases database leases before SDK I/O. A process crash
or ambiguous transport outcome leaves its intent pending; age and an expired worker lease never prove that a
storage request stopped. Inspect an exact tenant-bound, metadata-only inventory:

```bash
uv run python scripts/recover_kb_purge.py --tenant TENANT --kind objects --deletion-id DELETION_UUID > inventory.json
```

The inventory gives completion, object count, hashed key-set identity, attempts, failure code, job ID and
unsettled writer metadata. It does not disclose object keys or document contents. For orphan recovery, follow
the stop/drain and storage-quiescence verification above, include `"kind": "objects"` in the proof, and pass
`--kind objects` with the same explicit tenant confirmation and deletion ID. The exact inventory CAS covers the
key set and every relevant writer; a changed inventory is refused. Use a fresh inventory after upgrading this
operator format. Reconciliation closes only externally verified intents and wakes the retained job; it does not
claim physical completion or delete tenant data itself.

Apply the additive migration before activating these writers and drain old source-removal/rebuild writers before
mixing versions. All participating workers need the existing full-purge version-list/delete and multipart grants.
An installation lacking those grants retains pending cleanup rather than reporting success. This receipt covers
the configured tenant bucket; the backup, replication and other-host limits above still apply. Earlier untracked
S3 orphans cannot be inferred from missing chunk rows and require a separately reviewed inventory; this change
does not claim historical or hosted cleanup.
