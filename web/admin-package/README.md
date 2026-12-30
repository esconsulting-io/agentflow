# AgentFlow Admin

Install the exact release candidate approved for your backend. The package includes the compiled Vue app, its SDK and Acorn UI, and the Node server. It needs Node 22.23.4 or newer within the supported Node 22–24 range. No source checkout or frontend build is required.

```sh
npm install --save-exact @es-agentflow/admin@<approved-version>
APP_PREVIEW_MODE=true npm exec -- agentflow-admin
```

Open http://127.0.0.1:8080/configuration/agents for the preview. The CLI binds to loopback by default. Set `HOST` and `PORT` explicitly for a container. The health endpoint is `/healthz`.

For a live installation, set `APP_PREVIEW_MODE=false`, `APP_ORIGIN`, `AGENTFLOW_API_URL` and your identity provider settings. For OIDC set `AUTH_PROVIDER=oidc`, `OIDC_ISSUER`, `OIDC_CLIENT_ID` and `OIDC_PROVIDER`. Register the app origin and its `/auth/callback` redirect with the provider. Use HTTPS for the public origin and backend. See the [runtime configuration guide](https://github.com/esconsulting-io/agentflow/blob/main/web/docs/container.md).

To manage the server lifecycle in an existing Node service, import the factory. It returns an unbound HTTP server.

```js
import { createAdminServer } from "@es-agentflow/admin";

const server = createAdminServer(process.env);
server.listen(8080, "127.0.0.1");
```

The installed package manifest records the source commit and bundled SDK and Acorn versions under `agentflow`. Pin the app independently of any SDK used by your own code.
