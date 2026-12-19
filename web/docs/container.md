# Run the web app as a container

`web/Dockerfile` builds the web app for Docker, Kubernetes, ECS or any other container host, without Cloudflare.
`server/node.ts` runs the Cloudflare Worker's own request handler (`src/worker.ts`) on Node and adds what Cloudflare
provides around it: the static files, the `index.html` fallback and a health check. Runtime configuration and the API
proxy therefore have one implementation. Change them in `src/worker.ts`, never in `server/`.

## Build

The Acorn UI packages are private, so the build needs a GitHub token with the `read:packages` scope. Pass it only as a
build secret. It is then an environment variable of the install command alone and is not stored in any layer, the image
history or the build log. Package scripts are turned off for that command, so a dependency cannot read the token. Never
pass it as a build argument.

```sh
# From the repository root
export GH_PACKAGES_TOKEN=<token>
docker build --secret id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN -t agentflow-web web
```

To check a built image yourself, run `web/scripts/ci/image-secrets.sh agentflow-web` with the same token set.

## Run

```sh
docker run --rm -p 8080:8080 \
  -e APP_PREVIEW_MODE=false \
  -e APP_ORIGIN=https://agentflow.example.com \
  -e AUTH_PROVIDER=auth0 \
  -e AUTH0_DOMAIN=login.example.com \
  -e AUTH0_CLIENT_ID=<SPA client ID> \
  -e AUTH0_AUDIENCE=https://api.example.com \
  -e AGENTFLOW_API_URL=https://api.example.com \
  agentflow-web
```

For any other OpenID Connect provider, replace the four `AUTH*` lines with:

```sh
  -e AUTH_PROVIDER=oidc \
  -e OIDC_ISSUER=https://idp.example.com/realms/acme \
  -e OIDC_CLIENT_ID=agentflow-web \
  -e OIDC_PROVIDER=keycloak \
```

`-e APP_PREVIEW_MODE=true` alone shows the app with sample data and no API. With neither setting complete, the app
reports that it needs setup. `/api/runtime-config` shows the resulting `mode`.

With Compose, next to an API on the same private network:

```yaml
services:
  web:
    image: agentflow-web
    ports: ["8080:8080"]
    read_only: true
    environment:
      APP_PREVIEW_MODE: "false"
      APP_ORIGIN: https://agentflow.example.com
      AUTH_PROVIDER: auth0
      AUTH0_DOMAIN: login.example.com
      AUTH0_CLIENT_ID: <SPA client ID>
      AUTH0_AUDIENCE: https://api.example.com
      AGENTFLOW_API_URL: http://api:8000
      AGENTFLOW_ALLOW_INSECURE_UPSTREAM: "true"
```

## Settings

Every setting in [Configure shared Auth0 sign-in](../README.md#configure-shared-auth0-sign-in),
[Sign in with any OpenID Connect provider](../README.md#sign-in-with-any-openid-connect-provider) and
[Use one tenant on the hosted API](../README.md#use-one-tenant-on-the-hosted-api) works the same way as an environment
variable. Leave out a setting you do not use; an empty `AGENTFLOW_TENANT_MODE` is not valid. The container does not start
while any `AUTH0_*` and any `OIDC_*` variable are both set, even empty.

If your tokens carry the tenant label or permissions as custom claims, also set `AUTH_CLAIM_NAMESPACE` to their prefix,
such as `https://example.com/`, with the same value as Core. Without it the app reads only standard claims, and an
invalid value makes the app report that it needs setup.

The container adds:

| Variable | Default | Meaning |
|---|---|---|
| `APP_ORIGIN` | `http://` plus the request's `Host` | The origin people open, such as `https://agentflow.example.com`. Set it whenever TLS ends in front of the container: `/.well-known/agentflow-cli.json` gives it to the CLI as the API address. `X-Forwarded-*` headers are not read. |
| `AGENTFLOW_ALLOW_INSECURE_UPSTREAM` | unset | `true` also accepts an `http://` `AGENTFLOW_API_URL`. User tokens then travel to the API unencrypted, so use it only on a private network. |
| `PORT`, `HOST` | `8080`, `0.0.0.0` | The address the server listens on. |

## Operate

- The server speaks plain HTTP. Put a TLS-terminating load balancer or ingress in front of it, and compress static files there.
- Turn response buffering off and allow long responses on that proxy, or chat replies will not stream.
- `GET /healthz` returns `200` while the server runs. It does not check the API or the configuration.
- The container runs as user 1000, writes nothing to disk and needs no capabilities.
- On `SIGTERM` it stops accepting connections and gives open streams 8 seconds to finish.

## Releases

`.github/workflows/web-image.yml` builds, starts and scans the image on every PR that changes `web/`. While the
repository variable `WEB_IMAGE_PUBLISH_ENABLED` is `true`, each Core release tag also publishes
`ghcr.io/esconsulting-io/agentflow-web:<tag>` (for example `v0.4.0`) for `linux/amd64` and `linux/arm64`. A published
version is never replaced. `web/scripts/ci/push-image.sh` builds both platforms once, searches that build and its log for
the package token, and pushes the same bytes only if the search finds nothing. The package is private until someone changes its visibility on GitHub.
