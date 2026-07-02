# Customer tools: Deno sandbox — implementation plan & status

Last updated: 2026-06-23

Replace the legacy WASM customer-tool path with a **Deno sandbox** for tenant JavaScript/TypeScript tools. Two registration surfaces share one runtime:

| Path | How tools are registered | Source storage |
|------|--------------------------|----------------|
| **A** | `POST /api/v1/agent/{id}/tools` (SDK `tools.create`) | Inline `function_code` in `tools.function_code` |
| **B** | `POST /api/v1/toolkits/*` (module import) | Shared module archived to tenant S3; per-tool rows have empty `function_code` |

Execution is always **positional exports** (`export function add_a_number(a, b)`), invoked by `export_name` + `param_names` through a warm Deno worker pool.

---

## Runtime architecture

```mermaid
flowchart LR
  subgraph api [API layer]
    A[Path A: management.register_tool]
    B[Path B: toolkits.import]
  end
  subgraph persist [Persistence]
    DB[(tools + agent_tools)]
    S3[(tenant S3: toolkits/modules/...)]
  end
  subgraph runtime [Execution]
    T[Tool._execute_securely_deno]
    MS[module_source.load_module_source]
    POOL[SandboxWorkerPool]
    DENO[Deno runner main.ts]
  end
  A --> DB
  B --> DB
  B --> S3
  T -->|inline code| POOL
  T -->|toolkit tool| MS --> S3
  MS --> POOL
  POOL --> DENO
```

**Python sandbox (unchanged):** `SecureExecutor` + RestrictedPython remains for legacy **Python** `function_code` only. `sandbox_mode="wasm"` and `sandbox_mode="deno"` are rejected at `SecureExecutor` construction; Deno tools use `DenoSandboxExecutor` instead.

---

## Implemented

### Deno sandbox core

| Component | Location | Notes |
|-----------|----------|-------|
| Runner subproject | `sandbox/agentflow-sandbox/` | stdio RPC (`invoke` / `shutdown`), `fetch` allowlist shim |
| argv builder | `framework/tools/sandbox/deno_argv.py` | `--deny-write`, `AGENTFLOW_DENO_PATH`, `AGENTFLOW_SANDBOX_RUNNER_ENTRY`, repo-local `main.ts` fallback |
| Executor | `framework/tools/sandbox/deno_executor.py` | Pool-backed `execute_export`; one-shot probe without pool |
| Worker pool | `framework/tools/sandbox/worker_pool.py` | Keyed by `source_hash` + `network_allowlist`; idle eviction (`SANDBOX_WORKER_*` env vars) |
| Startup probe | `framework/tools/sandbox/probe.py` | `CUSTOMER_TOOLKITS_ENABLED`, `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER` (legacy alias `CUSTOMER_TOOLKITS_REQUIRE_WASM`) |
| Docker image | `Dockerfile` `sandbox-builder` stage | Bundles Deno + `main.bundle.js` under `/opt/agentflow/` |

### Discovery & contracts

| Component | Location | Notes |
|-----------|----------|-------|
| `deno doc --json` discovery | `framework/tools/sandbox/deno_discover.py` | Requires on-disk Deno via `require_deno_executable()` |
| JSDoc → tool spec | `framework/tools/jsdoc_tool_parser.py` | **Every `export function` is a tool**; `@tool` tag no longer required |
| Path A normalizer | `framework/tools/sandbox/registration.py` | Merges API fields + JSDoc inference; rejects `sandbox_mode='restricted'` for JS |

### Path A — single-tool registration (SDK / management API)

| Surface | Location |
|---------|----------|
| Request models | `app/endpoints/shared.py` — `ToolRegistrationRequest`, `ToolUpdateRequest`, `ToolDryRunRequest` (`sandbox_mode`, `export_name`, `param_names`, `network_allowlist`, `integration_dependencies`) |
| Register / update / dry-run | `app/endpoints/management.py` — `_resolve_tool_registration_runtime`, `register_tool`, `update_tool`, `dry_run_tool` |
| Runtime execution | `framework/tools/tool.py` — `_execute_securely_deno` |
| Tool persistence | `framework/services/tool_service.py` — `customer_toolkit` + `sandbox_mode='deno'` validation |

**Fixes shipped:** dry-run calls `_execute_securely(validated_args, None)` (positional context, not `context=` kwarg).

### Path B — toolkit module import

| Surface | Location |
|---------|----------|
| Service | `framework/services/customer_toolkit_service.py` — validate, S3 archive, DB upsert, agent assignment, list/export/uninstall |
| HTTP routes | `app/endpoints/toolkits.py` — `/api/v1/toolkits/validate`, `import`, `list`, `export`, `DELETE /{module_name}` |
| Module load at runtime | `framework/tools/sandbox/module_source.py` — S3 download + in-process cache keyed by `sha256:s3_key` |

Toolkit tools: `tool_type=customer_toolkit`, `function_code=""`, metadata `module_name`, `module_s3_key`, `module_sha256`, `export_name`.

### Tool lifecycle (delete)

| Surface | Location |
|---------|----------|
| Unassign from agent | `DELETE /api/v1/agent/{id}/tools/{tool_id}` — existing behavior |
| Unassign + delete | Same route with `?permanent=true` when no other active assignments |
| Catalog delete | `DELETE /api/v1/agent/tools/catalog/{tool_id}` — soft-delete via `ToolService.delete_tool` |

### Integrations

| Surface | Location |
|---------|----------|
| Dependency registry | `framework/integrations/tool_dependencies.py` — static + `register_customer_tool_integration_dependencies` for DB-backed customer tools |
| Tenant integration CRUD | `app/endpoints/integrations.py` — `/api/v1/integrations/*` |
| Availability helpers | `framework/integrations/availability.py` |

JSDoc `@integration` / `@allowNet` are parsed into tool configuration. **Deno runtime does not yet inject integration credentials** — only hostname allowlisting via `fetch_shim.ts`.

### Local development ergonomics

| Item | Notes |
|------|-------|
| `S3_ENDPOINT_URL` / `AWS_ENDPOINT_URL_S3` | `framework/services/s3_service.py` — s3rver, LocalStack, MinIO |
| `make s3-create-bucket TENANT=… S3_ENDPOINT_URL=…` | Provisions tenant bucket against custom endpoint |
| Path A | No S3 required |
| Path B | S3 required (or future DB module store) |

### Tests (representative)

- `tests/unit/framework/test_deno_*.py`, `test_sandbox_worker_pool.py`, `test_deno_tool_registration.py`
- `tests/unit/framework/test_customer_toolkit_service.py`
- `tests/unit/app/test_toolkits_endpoint_contracts.py`
- `tests/unit/app/test_management_tool_listing.py` — dry-run, catalog delete, `permanent` unassign
- `tests/unit/framework/test_aws_client_lazy_init.py` — `S3_ENDPOINT_URL`

### Readiness

- `app/lifespan.py` — sandbox probe at startup; stored on `app.state.customer_toolkit_sandbox`
- `GET /ready` — 503 when `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=true` and probe failed

---

## Current status

**Shipped and usable for local Path A + Path B** when:

1. Deno is on disk (`AGENTFLOW_DENO_PATH` or PATH).
2. `CUSTOMER_TOOLKITS_ENABLED=true`.
3. For Path B: tenant S3 bucket exists (real AWS or s3rver via `S3_ENDPOINT_URL`).
4. `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=false` for permissive local `/ready` (or Deno probe must pass).

**WASM customer-tool execution is removed** from `SecureExecutor`; docs in `docs/extending.md` and `tools/data/README.md` still mention WASM and should be updated.

**agentflow-python-sdk** is partially aligned (catalog `tools.delete`, `agents.tools.delete(..., permanent=True)`); full Deno fields on `tools.create` / `toolkits.import` and migration guide remain follow-up work in that repo.

---

## Deferred (consciously not done)

| Topic | Rationale |
|-------|-----------|
| Per-worker RPC pipelining / higher `SANDBOX_MAX_WORKERS` tuning | Import is rare; optimize execution pool only when measured |
| DB-backed toolkit module storage | S3 + s3rver covers local dev; DB table is optional simplification |
| s3rver-friendly `ensure_bucket_provisioned` | `put_public_access_block` / `put_bucket_encryption` may fail on mock S3; toolkit import only needs `upload_bytes` |
| S3 path-style addressing config | Add if virtual-hosted style breaks a specific mock endpoint |

---

## Next steps (recommended order)

### 1. SDK & docs (consumer-facing)

- [ ] Finish **agentflow-python-sdk** migration: Deno fields on `tools.create` / `update` / `dry_run`; Path B `toolkits.validate` / `import` / `list` / `export` / `uninstall`.
- [ ] Update **`docs/extending.md`** — Deno sandbox, drop WASM references; document Path A vs B, JSDoc tags, env vars.
- [ ] Add **`S3_ENDPOINT_URL`** to `.env.sample` with s3rver example.

### 2. Integration runtime in Deno

- [ ] Inject resolved integration credentials into the sandbox (server-side fetch proxy or scoped env) so `@integration perplexity` tools work inside customer JS, not just allowlisted `fetch`.
- [ ] Wire `framework/integrations/availability.py` into tool listing / execution preflight for customer tools with `integration_dependencies`.

### 3. Hardening & ops

- [ ] Optional: skip bucket encryption/public-access calls when `S3_ENDPOINT_URL` is set (mock-friendly provision).
- [ ] Metrics on sandbox pool (active workers, evictions, RPC latency) — extend existing custom-tool execution observability in `Tool._observe_custom_secure_tool_execution`.
- [ ] Production readiness checklist: `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=true`, bundled runner in image, Deno smoke in CI.

### 4. Optional: DB module store

- [ ] `customer_toolkit_modules` table (`module_name`, `source`, `sha256`, `filename`) if we want Path B without any S3 locally.
- [ ] `load_module_source` reads DB first, falls back to S3 for migrated rows.

### 5. E2E validation

- [ ] Component test: import toolkit module → assign → `tools.run` / agent chat invokes export.
- [ ] CI job with Deno installed (or Docker sandbox-builder smoke binary).

---

## Local dev quick reference

```bash
# Deno + toolkits
CUSTOMER_TOOLKITS_ENABLED=true
CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=false   # or true once Deno probe passes
AGENTFLOW_DENO_PATH=/path/to/deno                # if not on PATH
DEV_AUTH_BYPASS=true

# Path B — s3rver on [::1]:4569
S3_ENDPOINT_URL=http://[::1]:4569
AWS_ACCESS_KEY_ID=S3rver
AWS_SECRET_ACCESS_KEY=S3rver
AWS_REGION=us-east-1

make s3-create-bucket TENANT=your-tenant S3_ENDPOINT_URL=http://[::1]:4569
# Bucket: syncly-dev-{tenant}-pipeline (unless BUCKET_PREFIX / ENVIRONMENT overridden)
```

**Path A only:** skip S3 env vars; register inline JS/TS via management API or SDK.

---

## Key env vars

| Variable | Purpose |
|----------|---------|
| `CUSTOMER_TOOLKITS_ENABLED` | Gate toolkit HTTP routes and feature |
| `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER` | Fail startup / `/ready` if Deno probe fails |
| `AGENTFLOW_DENO_PATH` | Deno binary |
| `AGENTFLOW_SANDBOX_RUNNER_ENTRY` | Override runner (`main.ts` or bundle) |
| `SANDBOX_MAX_WORKERS` | Worker pool cap (default 20) |
| `SANDBOX_WORKER_IDLE_TTL_SECONDS` | Idle worker TTL (default 300) |
| `SANDBOX_WORKER_EVICT_INTERVAL_SECONDS` | Background eviction sweep (default 60) |
| `S3_ENDPOINT_URL` | Custom S3 endpoint (s3rver, LocalStack, MinIO) |

---

## File index

```
sandbox/agentflow-sandbox/          # Deno runner (RPC, invoke, fetch shim)
framework/tools/sandbox/            # Python sandbox integration
framework/tools/jsdoc_tool_parser.py
framework/services/customer_toolkit_service.py
framework/tools/sandbox/module_source.py
app/endpoints/toolkits.py
app/endpoints/management.py           # Path A register / update / dry-run / delete
app/endpoints/integrations.py
framework/integrations/tool_dependencies.py
framework/services/s3_service.py
```
