# Knowledge-base creation operations

Knowledge-base creation can run through a durable operation instead of a request-owned task. The capability is off by
default and all new-table reads, worker dispatch, and recovery scans remain inert while it is off.

## Rollout

1. Deploy the application with `KB_CREATION_OPERATIONS_ENABLED=false`. Verify `/ready`, existing KB create/list/search,
   and batch/scheduled workers against the previous tenant schema. Before reusing an existing bucket, the
   tenant-provisioning role needs `s3:ListBucket`, `s3:GetBucketPublicAccessBlock`,
   `s3:PutBucketPublicAccessBlock`, `s3:GetEncryptionConfiguration`, and `s3:PutEncryptionConfiguration`.
2. Provision every existing tenant bucket through the normal tenant-provisioning path. Give the migration job permission to
   inspect tenant buckets and to read/write bucket lifecycle
   configuration. Set `KB_CREATION_OPERATIONS_ENABLED=true` on the migration job (the API and workers remain off), and
   set the intended `KB_CREATION_RETENTION_DAYS`. Explicitly set `ENVIRONMENT`, `BUCKET_PREFIX`, `AWS_REGION`, and any
   custom S3 endpoint to the same values used by the API and workers. For each tenant, the job first applies the database
   migration and then refuses to create a missing bucket during storage reconciliation. A mismatched release identity
   therefore blocks promotion after the schema has been advanced, and the job remains safe to rerun. It installs the
   `temp/` lifecycle rule only on the
   expected existing bucket, preserves longer existing AgentFlow retention rules, rejects shorter overlapping rules,
   and does not rewrite existing bucket encryption during reconciliation.
3. Confirm `0137_kb_creation_operations` is the migration head in every tenant database and verify table/index counts. Run
   `scripts/audit_kb_creation_readiness.py TENANT` first, review verified/quarantined/rejected counts, then use
   `--apply-quarantine` only after the tenant owner approves the reported rows.
4. Re-run the same migration/storage reconciliation immediately before enabling traffic so tenants provisioned during the
   rollout window also receive the lifecycle rule. Verify the batch-worker deployment consumes `kb_create` jobs and the
   `kb_creation_recovery` scheduled job exists.
5. Set `KB_CREATION_OPERATIONS_ENABLED=true` for an internal tenant. Confirm
   `GET /api/v1/knowledge-bases/capabilities` reports `features.creation_operations=true`. Before enabling it, give the
   API role `s3:GetLifecycleConfiguration`; each durable file/archive request validates retention before accepting input.
   Once the capability is enabled, the tenant-provisioning role also needs `s3:GetLifecycleConfiguration` and
   `s3:PutLifecycleConfiguration` for every newly provisioned tenant.
6. Submit one file and one website operation. Confirm provisional rows remain inactive, publication exposes one KB, and
   cancellation/failure reaches verified cleanup before Retry is offered.
7. Expand tenant enablement only while the monitors below remain healthy. Disable the capability to stop new operation
   traffic; existing published KBs stay active and usable.

Required migration-job S3 actions are `s3:ListBucket`, `s3:GetBucketPublicAccessBlock`,
`s3:PutBucketPublicAccessBlock`, `s3:GetEncryptionConfiguration`, `s3:PutEncryptionConfiguration`,
`s3:GetLifecycleConfiguration`, and `s3:PutLifecycleConfiguration`. Reconciliation
deliberately leaves an existing bucket's encryption policy (including SSE-KMS) unchanged. While durable creation is
off, normal tenant provisioning does not require lifecycle permissions. Lowering
`KB_CREATION_RETENTION_DAYS` does not shorten an already-installed lifecycle rule automatically; drain old retry windows
before applying a shorter rule through a separately reviewed operator change. When raising the retention window, first
run storage reconciliation with the higher value and verify every tenant, then deploy that value to API and worker
processes; reversing that order makes durable file/archive creation fail closed until the lifecycle rule catches up.

S3-compatible local development may set `S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT=true`, but only together with an explicit
development/test `ENVIRONMENT`; non-loopback services must also be named in
`S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS`. Production, unknown environments, remote custom
endpoints, and broad `InvalidRequest` responses always fail closed when bucket hardening cannot be applied.

Downgrade drops only the five creation-operation tables. It does not alter existing knowledge-base rows or chunks.

## Operator signals

Creation logs use an operation ID, batch job ID, tenant, stage/outcome, and a redacted diagnostic reference. They must
not include source content, credentials, retained-input paths, or dependency response bodies.

Alert-ready starting thresholds:

- stuck active attempt: lease or heartbeat age over 15 minutes;
- cleanup backlog: `cleanup_pending` age over 30 minutes;
- exhausted cleanup: any `escalated` transition;
- creation failure rate: terminal failures exceed 10% over 15 minutes with at least 10 attempts;
- retained-input expiry: deletion failures on any recovery scan;
- active-operation saturation: a tenant repeatedly reaches `KB_CREATION_MAX_ACTIVE_PER_TENANT`.

Metrics emitted by the lifecycle include accepted operations, terminal outcomes, recovered leases, and retention expiry.
Structured events include `knowledge_base_creation_failed`, `knowledge_base_creation_cleanup_pending`, and
`knowledge_base_creation_recovery_completed`.

## Recovery

1. Look up the operation and latest attempt by the redacted diagnostic reference. Confirm the tenant before every query.
2. Inspect transition history, lease/heartbeat, manifest custody, and resource-ledger cleanup states. Never infer cleanup
   from a missing provisional KB row alone.
3. For stale execution, let the scheduled recovery scan requeue the persisted checkpoint. Do not create a second logical
   operation or manually activate the provisional row.
4. For cleanup pending, restore the failed dependency and let compensation replay. Escalated cleanup requires operator
   review of every non-verified ledger entry before resuming it.
5. For expired inputs, require a new source submission. Do not restore Retry by extending the timestamp or copying an
   unverified object into the manifest.
6. Publication is worker-owned. Operators must not set `knowledge_bases.is_active=true` or mark an operation ready by
   hand; readiness requires indexed chunks and the publish fence.
