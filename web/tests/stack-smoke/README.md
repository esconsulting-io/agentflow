# Web smoke tests

The first case runs the built web container against bare Core without any extension or paid model. `run.sh` starts the [local Keycloak](../oidc/README.md), boots Core with `scripts/stack_e2e.sh` and its scripted
model provider, runs [smoke.spec.ts](smoke.spec.ts) in the browser image that web CI pins, and stops the container with
`SIGTERM`.

The second case starts a fresh web container with tenant switching enabled. It points to a separate Core API
on the same stack, sharing the migrated database, worker and Keycloak. Only that API loads
[the fixture](../../../tests/fixtures/northwind_oidc.py), which registers the Northwind example and grants Lyon
to Ana and Austin to Sam by Keycloak subject in the disposable tenant. [The browser test](northwind.spec.ts) checks that Ana
can open Lyon’s agents through Europe and that both the web app and Core refuse Austin for Ana. Sam can select “Americas · Browse only” and open Austin’s agents.
Core rejects a direct regional exchange with Sam’s sign-in.

Both APIs disable the development authentication bypass. Ana signs in through the local realm like any member.
The fixture requires development mode and local development, and Core verifies the token against the configured
issuer and audience. The HTTP loopback issuer requires local development.

```sh
# From the repository root, after `uv sync --locked` and `pnpm install` in web/. Needs Docker, Postgres with pgvector
# and Redis: see E2E_POSTGRES_URL and E2E_REDIS_URL in scripts/stack_e2e.sh.
docker build --secret id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN -t agentflow-web web
web/tests/stack-smoke/run.sh agentflow-web      # add a number to run it that many times
```

Set `WEB_PORT` and `OIDC_PORT` when 5173 or 8180 is taken. Logs and browser traces are in
`tests/stack_e2e/.stack-web/`.

The `web smoke` job of `.github/workflows/stack-e2e-full.yml` runs it for every rc and stable Core release, and by hand.
Web CI calls the Northwind profile on web and Core scope or sign-in PRs. A selected PR check fails on error.
A failure shows in the release run without blocking release. Manual runs fail on a smoke failure.
The default `full` profile runs the stack suite and both web cases. To time just the browser job, dispatch
with profile `web` (both), `bare` or `northwind`. Locally set `WEB_SMOKE` to the same value.
