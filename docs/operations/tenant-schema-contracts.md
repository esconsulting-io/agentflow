# Tenant schema and retained identity contracts

## Timestamp storage

Runtime PostgreSQL connections request `timezone=UTC` in their startup settings.
Online Alembic requests the same setting through libpq startup options; generated
offline migration SQL sets UTC before applying revisions. This adds no query per
transaction or checkout, changes no stored row, and leaves historical revision
bytes intact.

The schema contains both UTC-naive legacy columns and timezone-aware columns.
A database configured with another time zone previously made defaults such as
`now()` store local wall time in naive columns, although runtime readers treated
those values as UTC. The connection setting prevents that new-write mismatch.
Reporting in a local zone should use an explicit `AT TIME ZONE` expression rather
than changing the write session's time zone.

Prepared-statement cache options remain unchanged. `TimeZone` is a default
tracked startup parameter in [PgBouncer's configuration contract](https://www.pgbouncer.org/config#track_extra_parameters).
Local qualification exercises both driver modes against PostgreSQL; it does not
claim a separately deployed proxy. A proxy must retain normal `TimeZone` tracking;
explicitly ignoring that startup parameter removes the client-side guarantee.

This is not a global timestamp-type migration. Converting existing naive columns
needs an explicit expand/contract plan and historical timezone evidence. Values
already written under a non-UTC session cannot safely be repaired from their
column type alone. Rolling back the client setting restores database/role timezone
inheritance; it does not convert any value. Keep database/role defaults at UTC if
rolling back a deployment that writes legacy naive columns.

The current ORM module imports data contracts, constants and schema helpers; a
fresh import does not load the Agent runtime, LiteLLM or PostgreSQL implementation.
A domain-package split is separate architectural work, not a timestamp repair.

## Retained tenant labels

Application tables live in the selected tenant database. Some rows deliberately
retain tenant labels for a second, distinct contract:

- Provider attempts, usage, reporting and outbox records preserve durable audit,
  export and idempotency identities. Removing labels would change financial keys.
- Cached tool results compare their retained owner label and conversation with
  the current execution identity; database selection separately enforces the
  canonical bound tenant. Unbound execution reads miss and writes skip caching.
- Scheduled jobs and executions retain tenant-labelled catalog/occurrence keys.
  Bootstrap and polling bind the tenant database before accessing these rows.
- Runtime session snapshots bind retained tenant identity to the signed principal,
  family generation, policy and scope. Issuance binds the corresponding tenant
  context before acquiring its database session.

These are not evidence of a shared application database. Current scoped checks
and local two-database proofs do not establish a complete fleet inventory or
prove every historical writer. Unexpected retained labels require a scoped
operator audit with original provenance; do not delete columns or relabel
financial/session evidence speculatively.

Run `uv run python -m scripts.audit_tenant_labels --tenant <exact-tenant>` to inventory
retained labels in one tenant database. Repeat `--tenant` for a reviewed list, or omit
it to use the standard tenant discovery configuration. The report includes the
selected tenant, relation, label column, total rows, null labels and mismatched
labels. It excludes row identities, foreign label values and stored payloads.
Connections use a read-only transaction and a 30-second statement timeout.
Unavailable databases, timed-out scans and databases with no label columns fail
the command. Null historical labels are reported separately from mismatches.

The scan can read an entire table. Run it as an operator audit with an appropriate
maintenance window for the installation. Preserve the JSON receipt and the exact
tenant inventory alongside the deployment evidence. Investigate any mismatch
against the original writer and financial/session provenance before repair.
