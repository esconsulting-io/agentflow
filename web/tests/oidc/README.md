# Local sign-in provider

A throwaway Keycloak for testing real sign-in against real Core. Its users and passwords are public test values: never
expose it beyond this machine.

```sh
# From web/. WEB_ORIGIN is where the app will be served; the default is http://127.0.0.1:5173.
docker compose -f tests/oidc/compose.yml up -d --wait
```

| User | Password | Core permission |
|---|---|---|
| `admin` | `admin` | `agentflow:admin` |
| `member` | `member` | none |
| `ana` | `ana` | none (Lyon grant in the Northwind smoke only) |
| `sam` | `sam` | none (Austin grant in the Northwind smoke only) |

Start Core with `LOCAL_DEVELOPMENT=true`, `DEV_AUTH_BYPASS=false` and:

```sh
AGENTFLOW_AUTH_DEFAULT_TENANT=agentflow
AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer": "http://127.0.0.1:8180/realms/agentflow", "audiences": ["agentflow-api"], "provider": "keycloak", "discovery": true}]'
```

Give the app these settings, in `.dev.vars` for `pnpm dev` or as environment variables of the container:

```sh
APP_PREVIEW_MODE=false
AUTH_PROVIDER=oidc
OIDC_ISSUER=http://127.0.0.1:8180/realms/agentflow
OIDC_CLIENT_ID=agentflow-web
OIDC_PROVIDER=keycloak
AGENTFLOW_API_URL=http://127.0.0.1:8000
AGENTFLOW_ALLOW_INSECURE_UPSTREAM=true
```

The container reaches Core on the host with `--network host -e HOST=127.0.0.1 -e PORT=5173`. Open the app at exactly
`WEB_ORIGIN`, then run the checks: an admin signs in, opens the workspace, renews the session and signs out, and a
user without the admin permission gets Chat and no admin page. They also pass with `AGENTFLOW_TENANT_MODE=fixed` and
`AGENTFLOW_TENANT=agentflow`.

```sh
pnpm exec playwright test --config playwright.oidc.config.ts
docker compose -f tests/oidc/compose.yml down
```

Other suites can sign in with `signInWithKeycloak` from [sign-in.ts](sign-in.ts).
