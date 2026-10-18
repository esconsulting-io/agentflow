# Scoped knowledge-base ownership rollout

Knowledge-base owner scope is a security boundary. Product-wide visibility is
represented by an explicit product owner tuple. A null tuple means
**unclassified legacy data** and must never be interpreted as product-global.

The `0224_scoped_knowledge_base_ownership` migration is additive: it adds
nullable owner columns, validates all-or-none tuple constraints, and prevents a
classified owner from being changed or cleared. Nullable columns allow the
inventory and reviewed backfill to run before strict reads are enabled; they do
not define supported steady-state behavior.

## Preflight

Run both tools from the exact candidate checkout and retain their JSON output:

```bash
python scripts/audit_tenant_migration_heads.py
python scripts/kb_owner_inventory.py
```

The migration-head auditor opens each database with PostgreSQL
`default_transaction_read_only=on` and requires every tenant to be at the exact
core head and every configured extension head. The owner inventory reports only
stable resource identifiers, code-declared system-KB identity, owner/binding
facts, and counts; it does not emit KB names, source paths, or content. Tenant
metadata is never accepted as system-KB evidence.

An owner inventory is ready for strict reads only when every KB has either a
complete owner tuple or an enforced quarantine receipt. It is ready for strict
creation only when every non-terminal creation operation has a versioned owner
tuple.

## Reviewed classification manifest

Do not infer ownership from a missing binding, a single binding, creator
identity, `is_public`, or tenant metadata. An active exact-scope binding is
required for ordinary KB assignment. A code-declared system-KB ID may instead
support product-scope assignment; it cannot support an HQ/account assignment.
A reviewed manifest must cover every unknown in each targeted tenant exactly
once:

```json
{
  "version": 1,
  "reviewed_by": "security-reviewer@example.com",
  "change_id": "SEC-1234",
  "classifications": [
    {
      "tenant": "demo_bms",
      "kb_id": "00000000-0000-4000-8000-000000000001",
      "action": "assign",
      "owner": {
        "provider": "xplor",
        "scope_type": "product",
        "scope_id": "demo-bms"
      },
      "evidence": "Reviewed code declaration and deployment record",
      "expected_updated_at": "2026-09-10T12:00:00+00:00"
    },
    {
      "tenant": "demo_bms",
      "kb_id": "00000000-0000-4000-8000-000000000002",
      "action": "quarantine",
      "reason": "No trustworthy owner evidence",
      "evidence": "No creation or binding record",
      "expected_updated_at": "2026-09-10T12:00:00+00:00"
    }
  ]
}
```

Apply it in bounded, rerunnable batches:

```bash
python scripts/kb_owner_inventory.py \
  --tenant demo_bms \
  --manifest reviewed-kb-owners.json \
  --apply \
  --batch-size 100
```

The tool rejects partial coverage, stale `updated_at` evidence, duplicate
entries or JSON keys, unknown manifest fields, changed immutable owners, an
owner that does not match an active binding, or a mismatch between targeted and
manifest tenants. Assignment writes the exact reviewed tuple. Quarantine makes
the KB unavailable and records a manifest-digest receipt without assigning an
owner. Receipts live in dedicated control-plane columns, never tenant metadata,
chunk metadata, or cache fingerprints. Replaying the same manifest is
idempotent.

## Promotion order

1. Disable KB creation at ingress and drain non-terminal creation operations.
2. Stop every old API, worker, scheduler, and recovery process.
3. Apply core and extension migrations to every tenant database.
4. Require the exact-head audit to pass everywhere.
5. Capture the read-only owner inventory and obtain reviewed classifications.
6. Apply the manifest in bounded batches; investigate any stale-row failure.
7. Require zero unknowns and zero ownerless non-terminal
   operations.
8. Deploy only owner-aware API and worker images, then enable strict creation.
9. Enable strict reads and run product/HQ/account/sibling canaries through the
   exact composed image.
10. Observe denial, quarantine, ownerless, snapshot-revocation, and cache
    telemetry before advancing rollout.

Do not roll back to an image that treats null ownership as tenant-global. A
compatible rollback must understand explicit owners and keep ownerless reads
disabled. The migration refuses to downgrade after any owner, creation intent,
or quarantine/classification receipt exists. The
`ALLOW_DESTRUCTIVE_KB_OWNER_DOWNGRADE=1` override discards that boundary and is
only for an explicitly approved snapshot-restoration procedure. Database
restoration requires the approved pre-cutover snapshot and the same invariant
checks.

Wikis and memories remain disabled throughout this rollout. Their enablement is
a separate change gated on green composed-image KB isolation evidence and zero
ownerless active resources.

## Scope enforcement phases

Set `AGENTFLOW_KB_SCOPE_ENFORCEMENT` identically on every API and worker replica:

- `compatible` (the default) permits ownerless legacy requests without a
  selected scope. Classified KBs always require their authorized scope.
- `strict_creation` requires an authorized scope for new KB creation while
  ownerless legacy reads remain available during the reviewed backfill.
- `strict` requires an authorized selected or signed runtime scope for every KB
  access path. Requests cannot bypass isolation by omitting the scope headers.

Unknown values fail closed with `503`. Promote to `strict_creation` only at step
8 above and to `strict` only at step 9, after every targeted tenant reports zero
unknown owners. Roll back only to `strict_creation`; returning to `compatible`
also permits ownerless creation. Neither compatibility phase permits classified
owners to bypass scope selection.
