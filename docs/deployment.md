# AgentFlow Deployment Guide

This guide is the go-forward path for running AgentFlow locally, in Docker,
and in ECS. There is no `agentflow db upgrade` CLI in this backend repo; use
the Make targets and scripts below.

## Local Full Stack

1. Install Python 3.11, `uv`, and Docker.
2. Create env:

   ```bash
   cp .env.sample .env
   ```

3. Set these required Docker Compose values in `.env`:

   ```bash
   OPENAI_API_KEY=sk-proj-...
   DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
   DEV_AUTH_BYPASS=true
   DEV_TENANT_NAME=agentflow
   DEV_USER_ID=local-dev
   TENANT=agentflow
   TENANT_NAMES=agentflow
   PREWARM_TENANTS=agentflow
   ```

4. Start Postgres, Redis, and the hot-reload API:

   ```bash
   make dev-db
   make db-migrate-docker
   make health
   make doctor
   ```

   `make doctor` probes `http://localhost:8001` by default because the dev
   container publishes the API on that port. Override with
   `DOCTOR_BASE_URL=http://localhost:8000 make doctor` for the production
   container or a host-run server.

5. Use these probes:

   ```bash
   curl http://localhost:8001/health  # liveness
   curl http://localhost:8001/ready   # readiness, requires DB
   open http://localhost:8001/docs
   ```

## Health/Docs-Only Mode

Use this only to inspect imports, `/health`, or OpenAPI without a database.
It is not an agent runtime.

```bash
uv sync --locked
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn main:app --reload --port 8000
```

Do not run migrations or deployment jobs in this mode. Migration commands fail
when `DATABASE_URL` is missing unless `AGENTFLOW_ALLOW_NO_DATABASE=true` is set.

## Docker vs Host Database URLs

Use the container hostname from inside Docker Compose:

```text
postgresql://postgres:postgres@postgres:5432/agentflow
```

Use localhost for host-run scripts:

```text
postgresql://postgres:postgres@localhost:5432/agentflow
```

If your `.env` contains the Docker URL, prefer Docker commands such as
`make db-migrate-docker`. If you run Python scripts directly from your laptop,
override the URL for that command:

```bash
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python scripts/db_migrate.py
```

## Production Deployments

Application deploys are split across two repositories:

1. This repo builds and publishes the AgentFlow Docker image with
   `.github/workflows/publish-image.yml`.
2. `esconsulting-io/agentflow-infra` owns the Terraform/ECS rollout with
   `.github/workflows/terraform-deploy.yml`.
3. The infra workflow updates the ECS task definitions, waits for service
   steady state, and runs the tenant-aware ECS migration task.
4. Smoke-test `/health`, `/ready`, and a versioned API route after rollout.

On push to `main`, `publish-image.yml` publishes the dev image and triggers the
dev `agentflow-infra` deploy with the exact image tag it just pushed. Manual
production runs of `publish-image.yml` publish the prod image and then trigger
the prod `agentflow-infra` deploy with that same image tag.

The app repo's `dev` and `prod` GitHub environments must provide
`WORKFLOW_DISPATCH_TOKEN` so the image workflow can dispatch the infra workflow.

The legacy `.github/workflows/deploy.yaml` workflow is intentionally disabled so
there is one deployment authority for ECS.

## JavaScript Website Rendering

Website knowledge-base ingestion fetches static HTML first. When the response is
a client-rendered application shell, AgentFlow can call Browserless `/content`
and pass the returned HTML through the existing extractor and crawler.
The integration sends its token in the `Authorization` header, never in the
request URL, so HTTP tracing cannot capture it as a query parameter.

Configure the capability with:

- `BROWSERLESS_ENABLED`: environment switch; keep `false` until the application
  version containing the fallback is deployed.
- `BROWSERLESS_BASE_URL`: fixed HTTPS Browserless origin, configured through
  nonsecret ECS environment values.
- `BROWSERLESS_TOKEN`: environment-specific token injected from Secrets Manager
  through the infrastructure repository's `service_secrets` input.
- `BROWSERLESS_TIMEOUT_SECONDS`, `BROWSERLESS_MAX_CONCURRENT_RENDERS`, and
  `BROWSERLESS_MAX_RETRIES`: bounds for provider latency and task concurrency.

Before production enablement, approve the provider region, retention/data
handling, and Browserless private-network/SSRF controls. Development rollout is:

1. Deploy the compatible AgentFlow image with rendering disabled.
2. Inject the development token and nonsecret settings, then enable rendering.
3. Create a website knowledge base for `https://syncly.us`; verify substantive
   multi-chunk content, rendered link discovery, and `completed` status.
4. Disable rendering temporarily and confirm a representative static site still
   ingests successfully while a JavaScript shell reports a redacted failure.
5. Compare `agentflow.knowledge.website.fetch` and
   `agentflow.knowledge.website.render` outcomes with Browserless request counts.
6. Promote the same configuration shape with a production-specific token.

For a provider incident, set `BROWSERLESS_ENABLED=false`. Static crawling stays
available; JavaScript-only sites fail with an actionable processing error. Roll
back the application image only if static crawling regresses. Do not use
Browserless `/unblock`, tenant cookies, or authenticated page credentials.

### Protected Deployment Files

The deploy workflow and repo-local GitHub scripts are intentionally protected:

- `.github/workflows/deploy.y*ml`
- `.github/scripts/**/*`

The active GitHub push ruleset `block-deploy-workflow-file-changes` rejects
pushes that modify those paths. CI also includes a PR guard for the same paths
so attempted changes fail with a clear message.

## Environment Matrix

| Variable | Required | Scope | Notes |
|---|---:|---|---|
| `AURORA_ENDPOINT`, `AURORA_USERNAME`, `AURORA_PASSWORD` | Production | API, migrations | Preferred tenant database connection settings. |
| `DATABASE_URL` | Local/fallback | API, migrations | Fallback DSN when `AURORA_*` is not set. |
| `DB_HEALTHCHECK_DATABASE` | Optional | API | Database used by `/ready` before a tenant is bound. Defaults to `postgres`; it does not exclude that database from tenant discovery. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional | API, workers | Per-tenant SQLAlchemy pool budget per process. Worst-case slots are roughly `replicas * tenants * (DB_POOL_SIZE + DB_MAX_OVERFLOW)`, plus one readiness slot per process. Defaults: `5` and `0`. Pool env vars are strict: malformed values fail startup instead of silently falling back. |
| `DB_POOL_PRE_PING`, `DB_POOL_USE_LIFO` | Optional | API, workers | QueuePool hygiene switches for stale sockets and idle-slot reuse. Both default to `true`. |
| `AGENTFLOW_ALLOW_NO_DATABASE` | No | API, scripts | Set `true` only for health/docs-only mode. |
| `OPENAI_API_KEY` | Usually | API | Required for OpenAI-backed LLM calls unless tenant BYOK supplies a key. |
| `OPENROUTER_API_KEY` | Optional | API | Platform default OpenRouter key; tenants may still store BYO OpenRouter keys. |
| `OPENROUTER_API_BASE` | Optional | API | OpenRouter-compatible base URL override. Defaults to LiteLLM/OpenRouter defaults when unset. |
| `OR_SITE_URL`, `OR_APP_NAME` | Optional | API | Sent as OpenRouter attribution headers for platform/local requests when configured. |
| `REDIS_URL` | Budget enforcement | API | Required for monthly budget reservations and shared rate limits; also enables shared cache behavior. Compose default is `redis://redis:6379`. |
| `TENANT` | Local/single tenant | API, scripts | Default tenant for local dev and single-tenant jobs. |
| `TENANT_NAMES` | Multi-tenant | workers, migrations | Comma or whitespace separated tenant DB names. |
| `PREWARM_TENANTS` | Recommended | API | Comma or whitespace separated tenants to bootstrap at startup. |
| `TENANT_DATABASES_EXCLUDE` | Optional | workers, migrations | Comma or whitespace separated non-tenant database names to skip during PostgreSQL discovery. |
| `DEV_AUTH_BYPASS` | Local only | API | Must never be true in production. |
| `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES` | Production | API | Trusted issuer/audience CSV for user JWTs (`issuer\|audience[;audience]`). Load-bearing for `/api/v1` routes. |
| `AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES` | Production | API | Trusted issuer/audience CSV for machine-to-machine JWTs. Load-bearing for internal service calls. |
| `AUTH0_M2M_REQUIRED_SCOPE` | M2M | API | Required scope claim on M2M tokens. |
| `AUTH_SERVICE_ISSUER`, `AUTH_SERVICE_AUDIENCE`, `AUTH_SERVICE_JWKS_URL` | Migration | API | Optional AgentFlow Auth service JWT verifier. Matching issuers are verified against the auth-service JWKS; other issuers keep the legacy Auth0 path. |
| `DD_TRACE_ENABLED`, `DD_LLMOBS_ENABLED`, `DD_LLMOBS_ML_APP` | Optional | API | Use lowercase `DD_LLMOBS_ML_APP`. |
| `BROWSERLESS_ENABLED`, `BROWSERLESS_BASE_URL` | JS website KBs | API | Static-first rendered HTML fallback. Enable only after the environment token and provider approval are in place. |
| `BROWSERLESS_TOKEN` | JS website KBs | API secret | Store in Secrets Manager and inject through `service_secrets`; never place it in nonsecret configuration. |
| `BROWSERLESS_TIMEOUT_SECONDS`, `BROWSERLESS_MAX_CONCURRENT_RENDERS`, `BROWSERLESS_MAX_RETRIES` | Optional | API | Bound provider latency, task concurrency, and transient retry amplification. |

## Auth Modes

Local development can use:

```bash
DEV_AUTH_BYPASS=true
DEV_TENANT_NAME=agentflow
DEV_USER_ID=local-dev
```

Production user calls use Auth0 bearer tokens. Internal machine-to-machine
calls use Auth0 M2M tokens plus the configured scope, and may pass the target
tenant/user context through the existing internal headers.

## Canonical Commands

```bash
uv sync --locked
uv run ruff check . --fix && uv run ruff format .
uv run pytest tests/unit -m "not slow and not real_api and not live" --no-cov
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python scripts/db_migrate.py
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow TENANT=agentflow uv run python scripts/migrate_tenants.py
make doctor
```

`scripts/migrate_all_databases.sh` remains only as a wrapper around
`scripts/migrate_tenants.py`.
