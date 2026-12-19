# Smoke test against bare Core

Runs the built web container against bare Core: no extension package, no Cloudflare Worker, no Vite server and no paid
model. `run.sh` starts the [local Keycloak](../oidc/README.md), boots Core with `scripts/stack_e2e.sh` and its scripted
model provider, runs [smoke.spec.ts](smoke.spec.ts) in the browser image that web CI pins, and stops the container with
`SIGTERM`.

```sh
# From the repository root, after `uv sync --locked` and `pnpm install` in web/. Needs Docker, Postgres with pgvector
# and Redis: see E2E_POSTGRES_URL and E2E_REDIS_URL in scripts/stack_e2e.sh.
docker build --secret id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN -t agentflow-web web
web/tests/stack-smoke/run.sh agentflow-web      # add a number to run it that many times
```

Set `WEB_PORT` and `OIDC_PORT` when 5173 or 8180 is taken. Logs and browser traces are in
`tests/stack_e2e/.stack-web/`.

The `web smoke` job of `.github/workflows/stack-e2e-full.yml` runs it for every rc and stable Core release, and by hand.
It never runs on a pull request. A failure shows in the release run but does not stop the release; a run started by hand
fails.
