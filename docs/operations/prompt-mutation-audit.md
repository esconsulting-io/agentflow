# Authored prompt mutation audit

Authenticated prompt-block creation and deletion join their existing catalog audit
and SQL mutation in one transaction. Creation also records the normal catalog
origin receipt. An audit/origin write failure prevents creation from committing;
an audit failure prevents soft deletion from committing. Delete authorization and
revision/reference checks use the locked current row in that transaction.

Audit records contain the signed actor/tenant, action, resource identity,
revision/availability and definition SHA-256. They do not copy prompt source or
full API detail bodies. Deletion records the exact locked stored definition's
hash, with a null `after` state. Source remains in the soft-deleted resource and
existing authored history under their existing authorization policy.

Caches invalidate after the successful commit. Public creation/deletion success
responses remain 201/204; existing conflict, protected-block, scope and reference
checks remain unchanged. Only the mutation helper's own session commits for
programmatic callers; an explicitly supplied session stays caller-owned.

The disposable PostgreSQL/HTTP regression fails actual audit INSERTs during both
create and delete, verifies retained resource/origin/audit state, then verifies the
successful metadata-only receipts. A process-local negative mutation restoring an
early delete commit fails because the block is no longer active after audit
failure. No installation data, migration, deployed state or retention policy was
changed. Other catalog/integration audit work has separate receipts; programmatic
writers without a supplied actor are not assigned an invented identity here.

## Composition publication

The authenticated composition PUT passes its signed actor through the existing
publish service. Its owning database transaction records the audit alongside the
config revision, touched block definitions and immutable source history. The
locked current config and touched definitions provide before/after hashes; block
IDs and mutated IDs remain readable metadata. No extra per-block query or separate
audit session is added, and the endpoint's redundant pre-publication config read
is removed. Existing expected-revision checks and history capture remain intact.

The supplied actor must match the writer and canonical tenant. Existing
programmatic callers may omit it; they keep their existing contract and are not
assigned a guessed actor. A no-op publication writes no audit event. The real
PostgreSQL/HTTP regression proves audit failure rolls back config, definition and
history together; a successful retry retains the old source in history and writes
only metadata/hashes to the audit. A post-commit-audit process mutation makes that
regression fail with the changed source/config still present. The targeted check
also rejects a different tenant's audit principal before changing state.
