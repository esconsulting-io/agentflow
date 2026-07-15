# Knowledge-base creation operations

Knowledge-base creation can run through a durable operation instead of a request-owned task. The capability is off by
default and all new-table reads, worker dispatch, and recovery scans remain inert while it is off.

## Rollout

1. Deploy the application with `KB_CREATION_OPERATIONS_ENABLED=false`. Verify `/ready`, existing KB create/list/search,
   and batch/scheduled workers against the previous tenant schema.
2. Apply `0137_kb_creation_operations` to every tenant database. Confirm the migration head and table/index counts. Run
   `scripts/audit_kb_creation_readiness.py TENANT` first, review verified/quarantined/rejected counts, then use
   `--apply-quarantine` only after the tenant owner approves the reported rows.
3. Verify the batch-worker deployment consumes `kb_create` jobs and the `kb_creation_recovery` scheduled job exists.
4. Set `KB_CREATION_OPERATIONS_ENABLED=true` for an internal tenant. Confirm
   `GET /api/v1/knowledge-bases/capabilities` reports `features.creation_operations=true`.
5. Submit one file and one website operation. Confirm provisional rows remain inactive, publication exposes one KB, and
   cancellation/failure reaches verified cleanup before Retry is offered.
6. Expand tenant enablement only while the monitors below remain healthy. Disable the capability to stop new operation
   traffic; existing published KBs stay active and usable.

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
