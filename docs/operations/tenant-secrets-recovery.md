# Tenant routing, secret cutover and recovery qualification

## Tenant routing

Multi-tenant API and worker installations must set `AGENTFLOW_TENANT_ROUTING_MODE=context`.
Authentication binds the signed tenant; workers enter `tenant_context` before business
reads. An unbound task fails before database/cache I/O despite ambient `TENANT` or DSN.
Intentional single-tenant installations and standalone utilities may explicitly select
`configured`. Operator/provisioner connections retain separate explicit authority.

Qualify extension-owned background entry points before changing a deployment. Core tests
do not prove an external composition or establish the settings currently deployed.
The PostgreSQL scenario in `test_control_database_retirement.py` uses two disposable
databases and tests unbound rejection, scoped outbox accounting and provider-tenant mismatch.
`test_tenant_identity_consistency.py` protects configured standalone operation, scope
restoration, conflicting identities and warm credential caches.

## MCP and LLM secret cutover

Revision `0506_bind_mcp_llm_secrets` authenticates ciphertext with domain, tenant and
identity constructed from trusted rows/callers, never from ciphertext. AES-GCM and the
existing master key remain in use; this neither rotates that key nor adds KMS.

| Value | Identity within the tenant |
| --- | --- |
| MCP OAuth client secret | Server ID |
| MCP credential | Server ID, credential scope, owner user ID, auth type |
| MCP dynamic registration | Server ID and client key (issuer/redirect fingerprint) |
| MCP OAuth flow | State hash, server ID, owner user ID |
| LLM credential, including Bedrock and archived rows | Configuration UUID and provider |

The credential's unique natural owner key preserves MCP row/grant identity across upserts.
LLM retries bind encryption to the winning configuration UUID. Readers never fall back to
unbound decryption on authentication failure.

This is a **maintenance cutover**, not a rolling migration:

1. Inventory every served tenant and its migration head using the existing deployment
   workflow. Retain encrypted backups and the existing `ENCRYPTION_KEY` through rollback.
   Tenant database names must remain stable because names participate in identity.
2. Stop all credential readers/writers: API, workers, OAuth callbacks and other consumers.
   Drain work using the installation's procedure. Old code cannot read bound ciphertext;
   new code cannot read unbound ciphertext. Restarting readers also discards warm keys.
3. Run the normal tenant migration workflow with the existing master key. This revision
   reads pages of 200 secrets, batches their updates and uses Alembic's transaction.
   Invalid ciphertext or a missing key aborts that tenant atomically. Never stamp past a
   failure or substitute a new key. Fleet upgrades are not atomic: record all tenant heads.
4. Start matching new code only after every served tenant is upgraded. Check LLM resolution,
   static MCP headers, registration reuse, callback consumption and token refresh.
   Tokens and metadata are preserved; routine reconnect is unnecessary.

Pending OAuth flows retain their client-setup check across both upgrade and rollback.
Only an unconsumed pending flow whose fingerprint matches the server's previous setup
receives the replacement fingerprint. Flows from a superseded client setup remain invalid.
The migration keeps this mapping in a transaction-local PostgreSQL temporary table.

Rollback: stop new readers/writers, retain the same master key, downgrade every served
tenant to `0505_drop_retired_tables`, then start old code. Downgrade decrypts
and re-encrypts without associated data, preserving values including edits since upgrade
while removing the binding protection. Never downgrade under live new readers or restore
stale credential backups over newer grants as a routine rollback.

`test_mcp_llm_secret_binding.py` covers populated upgrade/downgrade/re-upgrade, rollback on
corrupt payload, transplanted ciphertext rejection and MCP upsert stability on PostgreSQL.
It also completes real OAuth callback handling after cutover and rollback/re-upgrade,
while proving that superseded client setups never reach the token endpoint.

### MCP network qualification on macOS

The stack's MCP/OAuth transports ignore proxy variables and reject loopback/private
destinations. `scripts/stack_e2e.sh` can create a loopback address alias automatically
only on Linux with passwordless sudo; a native macOS run without a bound test address
cannot qualify these network paths.

Run the unchanged harness inside a disposable Linux container on an isolated Docker
bridge instead. Give that container a globally classified test address, such as
`11.22.33.44` on bridge subnet `11.22.33.0/24`, and set `E2E_PUBLIC_SITE_HOST` to that
address. Run API, worker, scripted provider and fake TLS server in that container;
provide PostgreSQL, Redis and LocalStack through `E2E_POSTGRES_URL`, `E2E_REDIS_URL`
and `E2E_S3_ENDPOINT_URL`. The container owns the test address, so no macOS route or
host alias is required. The harness generates its test CA and publishes
`E2E_FAKE_PUBLIC_ORIGIN`; production SSRF and TLS verification remain enabled.

The three `test_mcp_*` scenarios in `tests/stack_e2e/test_tools.py` qualify discovery,
tool/resource use, duplicate-import rejection and OAuth callback/token/reauthorization
over this network. Run them against the stack with its exported environment and
`--confcutdir=tests/stack_e2e -m stack`, then stop the stack and remove its containers
and bridge.

## Recovery under worker death

The existing recovery settings remain opt-in:

- `AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED`
- `AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED`
- `AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED` (requires both preceding settings)

A certified completed join can resume without repeating its tool effect or paid model
call. Lost dispatch has an uncertain outcome and must not be blindly replayed. This does
not establish exactly-once external effects. User-bearer catalogs remain outside automatic
foreground continuation eligibility.

Run against disposable PostgreSQL/Redis, with `DATABASE_URL`, `REDIS_URL` and
`BUDGET_TEST_REDIS_URL` pointing to those test services:

```bash
AGENTFLOW_TENANT_ROUTING_MODE=context uv run pytest --no-cov -q \
  tests/integration/test_foreground_join_recovery.py \
  tests/integration/test_foreground_approval_dispatch.py \
  tests/integration/test_foreground_approval_successors.py \
  tests/integration/test_foreground_approval_handoff.py
```

Fixtures terminate subprocesses with `os._exit` to bypass cleanup and also kill a live
worker. Scenarios cover Redis loss/restart, completed effects, uncertain dispatch,
revocation, stops, approval successor evidence, stale writers, turn budgets and settlement.
Provider HTTP is local; these scenarios make no paid provider calls.

Qualify the installation's actual composition and credential capabilities before enabling
flags. Use a bounded cohort and observe parked/failed continuations, stale jobs, duplicate
effects and unresolved budget holds. Drain supported work before disabling recovery;
retain durable evidence for diagnosis and recovery.
