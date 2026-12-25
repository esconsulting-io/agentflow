# Scoped knowledge-base ownership rollout

Knowledge-base owner scope follows the same rule as skills, artifact types and
prompt blocks (`agentflow_core/plugins/catalog_scope.py`):

- An ownerless KB (null owner tuple) is tenant-wide. Every caller may reach it,
  and a caller with no selected scope or with the directory root selected
  manages it.
- An owned KB belongs to one scope below the root. A caller whose selected path
  contains that scope reaches it; only a caller with exactly that scope selected
  manages it.
- A KB created with no selection or at the root is ownerless; one created below
  the root is owned by the selected leaf. A KB created under a selected scope is
  bound to that scope in its creation transaction.

Under a selected scope, the scope's effective KB bindings narrow reach further,
and content permissions (`is_public`, creator, tenant admin) apply as usual.
Migration `0362_root_owned_knowledge_bases_tenant_wide` cleared the owner of KBs
owned by a root scope, so they are tenant-wide.

The `0224_scoped_knowledge_base_ownership` migration added the owner columns,
validates all-or-none tuple constraints, and prevents an owner from being
changed outside a migration.

## Preflight

Run both tools from the exact candidate checkout and retain their JSON output:

```bash
python agentflow_core/scripts/audit_tenant_migration_heads.py
python agentflow_core/scripts/kb_owner_inventory.py
```

The migration-head auditor opens each database with PostgreSQL
`default_transaction_read_only=on` and requires every tenant to be at the exact
core head and every configured extension head. The owner inventory reports only
stable resource identifiers, code-declared system-KB identity, owner/binding
facts, and counts; it does not emit KB names, source paths, or content. Tenant
metadata is never accepted as system-KB evidence.

The owner inventory can move tenant-wide KBs into an owner scope or quarantine
them.

## Reviewed classification manifest

Do not infer ownership from a missing binding, a single binding, creator
identity, `is_public`, or tenant metadata. An active exact-scope binding is
required for ordinary KB assignment. A code-declared system-KB ID may instead
support product-scope assignment; it cannot support an HQ/account assignment.
A reviewed manifest must cover every tenant-wide KB in each targeted tenant exactly
once:

```json
{
  "version": 1,
  "reviewed_by": "security-reviewer@example.com",
  "change_id": "SEC-1234",
  "classifications": [
    {
      "tenant": "contoso",
      "kb_id": "00000000-0000-4000-8000-000000000001",
      "action": "assign",
      "owner": {
        "provider": "fabrikam",
        "scope_type": "product",
        "scope_id": "fabrikam-suite"
      },
      "evidence": "Reviewed code declaration and deployment record",
      "expected_updated_at": "2026-09-10T12:00:00+00:00"
    },
    {
      "tenant": "contoso",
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
python agentflow_core/scripts/kb_owner_inventory.py \
  --tenant contoso \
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

## Legacy local-upload quarantine

Old releases staged uploads in a name-keyed shared directory. The delete path
now removes only tracked files, reports any remaining directory as unverified,
and never recursively deletes a directory that could contain another tenant's
same-name files. Audit every resolved tenant before promotion:

```bash
python agentflow_core/scripts/quarantine_legacy_kb_uploads.py
```

After reviewing the JSON report, move only verified ownerless directories into
a recoverable quarantine location (never delete them in place):

```bash
python agentflow_core/scripts/quarantine_legacy_kb_uploads.py --apply --change-id SEC-1234
```

The apply mode leaves active names, names present in more than one tenant,
symlinks, and non-directory entries untouched for manual review. Retain the
quarantine until the rollout owner approves deletion under the normal data
retention process.

## Promotion order

1. Run `python agentflow_core/scripts/audit_kb_binding_canonicalization.py` while services are
   live. With no `--tenant`, the script requires full PostgreSQL discovery and
   refuses tenant-filtering environment variables. Resolve every reported
   policy conflict and unresolved deny by mapping it to a canonical UUID;
   orphaned grants and identical duplicates are handled by migration 0249.
2. Disable KB creation at ingress.
3. Stop every old API, worker, scheduler, and recovery process.
4. Apply core and extension migrations to every tenant database.
5. Require the exact-head audit to pass everywhere.
6. Optionally capture the read-only owner inventory and apply reviewed
   classifications for tenant-wide KBs that belong to one scope.
7. Run the legacy local-upload audit and quarantine reviewed ownerless
   directories under a recorded change ID.
8. Deploy owner-aware API and worker images and run product/HQ/account/sibling
   canaries through the exact composed image.
9. Observe denial, quarantine, snapshot-revocation, and cache telemetry.

The `0224` migration refuses to downgrade after any owner, creation intent,
or quarantine/classification receipt exists. The
`ALLOW_DESTRUCTIVE_KB_OWNER_DOWNGRADE=1` override discards that boundary and is
only for an explicitly approved snapshot-restoration procedure. Database
restoration requires the approved pre-cutover snapshot and the same invariant
checks.
