# Troubleshooting

## `/health` Passes But `/ready` Fails

`/health` is liveness: the process is up. `/ready` verifies database access.
Check `DATABASE_URL`, Postgres reachability, and migrations:

```bash
make doctor
make db-migrate-docker
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python scripts/db_migrate.py
```

## Migrations Fail Before Startup

Deployment migrations intentionally fail when `DATABASE_URL` is missing.
Set a real `DATABASE_URL`; use `AGENTFLOW_ALLOW_NO_DATABASE=true` only when
booting health/docs-only mode.

## Docker Starts With Wrong Database Credentials

The Docker-local default is:

```text
postgresql://postgres:postgres@postgres:5432/agentflow
```

From the host, use:

```text
postgresql://postgres:postgres@localhost:5432/agentflow
```

Run `make doctor` to catch drift between `DATABASE_URL` and `POSTGRES_*`.

## Tenant Routes Return 401

For local work, set:

```bash
DEV_AUTH_BYPASS=true
DEV_TENANT_NAME=agentflow
DEV_USER_ID=local-dev
```

For production, send a valid Auth0 bearer token whose issuer/audience pair
is enrolled in `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES` (user routes) or
`AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES` (machine-to-machine routes).

## Podcast Tool Fails With FFmpeg

`create_podcast_episode` stitches xAI TTS segments with FFmpeg. The app uses a
packaged FFmpeg binary when system `ffmpeg` is not on `PATH`; `make doctor`
shows which backend is available. If both are missing, install dependencies:

```bash
uv sync --locked
make doctor
```

## First Request Is Slow

Prewarm known tenants at startup:

```bash
PREWARM_TENANTS=agentflow,customer_a
```

This runs tenant bootstrap and warms agent/tool registry state before the
first user request.

## OpenAPI Route Looks Missing

System probes stay unversioned: `/`, `/health`, `/ready`, `/docs`.
Application routes live under `/api/v1/...`, for example
`/api/v1/artifacts/types` and `/api/v1/agent/{id}/chat`.
