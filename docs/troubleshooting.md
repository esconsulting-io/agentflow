# Troubleshooting

## `/health` Passes But `/ready` Fails

`/health` is liveness: the process is up. `/ready` verifies database access.
Check `DATABASE_URL`, Postgres reachability, and migrations:

```bash
make doctor
make db-migrate-docker
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python agentflow_core/scripts/db_migrate.py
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
```

For production, send a valid bearer token whose issuer and audience are listed in
`AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` (user routes) or `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS`
(machine-to-machine routes), or in their deprecated `AUTH0_*_TRUSTED_ISSUER_AUDIENCES` forms, or a user token
signed with the key in `AGENTFLOW_AUTH_STATIC_*`. A `503` for a
trusted issuer with `"discovery": true` means its discovery document could not be fetched or did not match; see
[authentication](authentication.md).

## Podcast Audio Fails With FFmpeg

Podcast episode audio is stitched from xAI TTS segments with FFmpeg. The app uses a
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

## An Agent Is Missing From The Agent List

`GET /api/v1/agents` leaves out an active agent whose per-agent enrichment fails
(for example malformed assigned-tool metadata) and returns the rest. Stored
configuration validation still fails the request rather than hiding a corrupt row.
Each row left out increments the DogStatsD counter
`agentflow.agent_catalog.listing.row_skipped` (tags `reason:<code>`,
`tenant:<tenant>`) and logs with `data.reason` set to the same code:

| `reason` | Log | Cause |
|---|---|---|
| `system_agent_not_in_release` | WARNING `agent_catalog.system_agent_not_in_release` | A system agent row whose implementation this process does not register. Expected while tasks of two releases serve one tenant during a rolling deploy or step-back; it stops when the rollout finishes. If it persists, the agent was removed from code without a migration retiring its rows (see `0511_retire_agentflow_designer`). |
| `malformed_tool_authority_metadata` | ERROR `agent_catalog.row_skipped` | An assigned tool's catalog or assignment metadata is invalid. |
| `invalid_sub_agent_approval_setting` | ERROR `agent_catalog.row_skipped` | A custom sub-agent's `require_approval` setting is malformed. |
| exception class name | ERROR `agent_catalog.row_skipped` | Any other per-agent enrichment failure. |

ERROR lines read `Skipping agent '<id>' ('<name>') in /agents listing: <reason>`
(for a validation failure: the failing field and error type, without the stored
value and without a traceback). Alert on the ERROR event; repair or retire the
row to clear it. The required `MainAgent` is never left out: if its row is
invalid the request fails.

## OpenAPI Route Looks Missing

System probes stay unversioned: `/`, `/health`, `/ready`, `/docs`.
Application routes live under `/api/v1/...`, for example
`/api/v1/artifact-types` and `/api/v1/agents/{agent_id}/chat`.
