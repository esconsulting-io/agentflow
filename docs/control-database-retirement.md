# Shared control database retirement

Startup, readiness, model selection, provider dispatch and tenant migration no longer connect to the shared control database. The tenant database owns immutable historical charges and budget accounting. Authenticated request context selects that database; background work carries an explicit tenant. Conflicting tenant context is rejected before accounting access.

There is no installation UUID setting, tenant ownership claim, clone rejection, or tenant identity registry. New execution records omit installation IDs. Existing installation IDs, provider/credential identifiers, charges, snapshots, attempts, outbox payloads, adjustments, balances, caps and generations remain historical evidence and are not rewritten.

| Responsibility | Authority |
| --- | --- |
| Model definitions and new price snapshots | Existing code-owned JSON and ModelSpec registry |
| Provider attribution | Existing tenant provider configuration and credential fingerprint |
| Historical accounting and recovery evidence | Selected tenant PostgreSQL database |
| Admission and reservation state | Existing tenant/Redis budget contracts |
| Retired shared catalog history | Retained archive, with no runtime reads or writes |

New platform provider scope hashes use the tenant and provider instead of a deployment UUID. Credential rotation still changes the credential version without changing that scope. Historical scope hashes remain unchanged; they are evidence, not access-control authority. BYO configuration identity is unchanged. No new database lookup or registry is introduced for these identifiers.

## Upgrade and rollback

Apply `0240_optional_installation` before running the new source. It changes only the installation-ID clause in the usage-envelope CHECK constraint. It does not scan or rewrite history, and retains the existing charge, digest, snapshot and provider-attribution checks. The replacement constraint is NOT VALID to avoid scanning the populated ledger and uses a five-second lock timeout. A timeout aborts the migration; retry during a suitable window.

Remove `AGENTFLOW_INSTALLATION_ID` from the new runtime configuration. It is not read or required. `AGENTFLOW_CONTROL_DATABASE_URL`, if still present, is parsed only to exclude the retired database from tenant discovery. `AGENTFLOW_RETIRED_DATABASE_NAMES` defaults to `agentflow_control`; include other retired names explicitly. The legacy control-database name setting remains an exclusion input. Serving-tenant selection is unchanged.

Code rollback retains the expanded schema and all newer history. The preceding code accepts a newer single Alembic revision for readiness. Do not run the preceding Alembic migration runner against the unknown new head. The new revision's explicit downgrade retains the expanded constraint rather than deleting data or inventing installation IDs.

Rollback prerequisites are operational, not new ownership checks:

1. Stop new dispatch and quiesce the candidate's writers. Drain/settle candidate outbox, batches and in-flight attempts with the candidate code. Old payload decoders require an installation ID and cannot safely resume newly captured work that omits it. Preserve unresolved evidence and finish recovery before proceeding.
2. Retain the old control database and its schema/data, backups, URL and original installation configuration for the preceding code, which still requires them. Restoring old code does not make its dependencies optional.
3. Keep the expanded tenant schema, Redis state, caps, generations and historical records. Run the old image's readiness and read/write checks before resuming traffic. Never relabel historical provider or installation identities to make rollback pass.

## Verification and local QA

Use isolated tenant PostgreSQL and Redis instances, with separate ports from existing QA services. Provider sends require explicit authorization.

- Exercise empty and populated upgrades, including exact pre/post history comparison, new charges without installation IDs, unchanged rejection of missing provider attribution, and compatible old writer behavior after schema rollback.
- Exercise two tenant databases through runtime routing and outbox draining. Each database must contain only its own usage; missing/conflicting worker tenant context must fail before writing.
- Start without either obsolete setting and with an unreachable retired control URL. Verify readiness and code pricing. Check budget enforcement OFF and ON, first-use/admin preparation, recovery and scheduled work using their existing financial gates.
- Compose both distributions with the exact candidate SHA. Xplor's migration receipt must name `0240_optional_installation`. Its local preview does not satisfy the published mirror/tag release gate.
- In the intended clients, verify Syncly chat and Xplor Bridge tenant/account selection, streaming, cancellation and usage display. Record unverified manual or paid-provider checks explicitly.

## Planning reconciliation and separate rollout

ES-276's installation-claim, clone-rejection and tenant identity-map criteria are superseded by the user's tenant-database authority decision. They must be reconciled in planning, not reintroduced as a release prerequisite. ES-277's no-control-database runtime and unchanged financial-accounting requirements remain applicable.

Merge/release ordering remains core, approved source mirrors/tags, extension pins, then separately authorized rollout. No enforcement flag change is implied. Shared database teardown is separate and requires a retained-data inventory, archive/restore proof, retention ownership and confirmation that no old replica or operational command still depends on it. This change does not delete or mutate the shared database.
