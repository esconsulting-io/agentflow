# AgentFlow TypeScript SDK

Install the Core release from public npm with `npm install @es-agentflow/sdk@core` after publication. Projects using the legacy `@useagentflow/sdk` can keep their GitHub Packages configuration while adopting the public SDK.

The package root exports generated API operations, request and response types, and the Fetch client. Pass a bearer token through the generated client's `auth` option. For an expiring user token, use the OAuth refresh hook. Set `token_url` to your identity provider's token endpoint, or `issuer` to discover it:

```ts
import {
  authenticatedFetch, createClient, UserBearer,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
} from "@es-agentflow/sdk";

const bearer = new UserBearer({
  token: accessToken, refresh_token: refreshToken, client_id: clientId,
  issuer: "https://idp.example.com/realms/acme",
});
const client = createClient({ baseUrl: endpoint, fetch: authenticatedFetch(bearer) });
const controller = new AbortController();
for await (const event of streamChatWithAgentApiV1AgentsAgentIdChatPost({
  client, path: {agent_id: agentId}, signal: controller.signal,
  body: {message: "Hello", message_id: crypto.randomUUID(), stream: true},
})) {
  console.log(event);
}
```

Call `controller.abort()` to disconnect. To stop work on the server, call `cancelConversationRunApiV1RunsRunIdCancelPost` with the run ID. The CLI installs separately as `@es-agentflow/cli@core`.

## Authentication

Every strategy plugs into `authenticatedFetch`, which retries a 401 once after `refresh()`.

**Local development.** Against a server running with `DEV_AUTH_BYPASS=true`, send no credentials:

```ts
const client = createClient({ baseUrl: "http://localhost:8000", fetch: authenticatedFetch(new DevBypass()) });
```

**Static bearer token.** For a token you already hold, such as a locally signed JWT, use `StaticBearerTokenProvider`. Add `tenant` and `delegated_user_id` only for machine tokens that act for a tenant and user:

```ts
const strategy = new TokenProviderAuthStrategy({
  provider: new StaticBearerTokenProvider(process.env.AGENTFLOW_TOKEN!),
});
```

**Any OAuth2 or OpenID Connect provider.** `M2MClientCredentials` runs the client-credentials grant against Auth0, Keycloak, Cognito, Entra ID, Clerk or any RFC 6749 token endpoint. Token requests are form-encoded. Pass `token_url`, or `issuer` to read the token endpoint from `{issuer}/.well-known/openid-configuration`. `audience` and `scope` are sent only when set. The tenant and acting user go out as `x-agentflow-tenant` and `x-agentflow-user-id`:

```ts
const strategy = new M2MClientCredentials({
  client_id: process.env.AGENTFLOW_CLIENT_ID!,
  client_secret: process.env.AGENTFLOW_CLIENT_SECRET!,
  token_url: "https://idp.example.com/realms/acme/protocol/openid-connect/token",
  audience: "agentflow-api", // only if your provider needs it
  tenant: "acme",
  on_behalf_of: "svc-agent",
});
```

Nothing falls back to a hosted identity provider: `M2MClientCredentials` without `token_url` or `issuer` throws, and `UserBearer` without one cannot refresh. The `auth0_domain` option still works but is deprecated: it maps to `https://<domain>/oauth/token`, keeps its old default audience, and prints a warning. Passing it together with `token_url` or `issuer` throws.

**Saved profiles.** `loadProfile(name)` reads `~/.agentflow/credentials.toml`, which the CLI writes:

```toml
[profiles.local]
endpoint = "http://localhost:8000"
strategy = "dev"

[profiles.token]
endpoint = "http://localhost:8000"
strategy = "bearer"
access_token_env = "AGENTFLOW_TOKEN"   # or access_token = "..."

[profiles.service]
endpoint = "https://agentflow.example.com"
strategy = "m2m"
client_id = "worker"
client_secret_env = "AGENTFLOW_CLIENT_SECRET"
token_url = "https://idp.example.com/oauth/token"   # or issuer = "https://idp.example.com/"
tenant = "acme"
on_behalf_of = "svc-agent"
```

Profiles saved with `auth0_domain` keep loading with a deprecation warning.

From the repository root, run `make cli-setup sdk-ts-test`. Run `make sdk-gen` after editing the API, then commit the spec and generated output. After merging a package change and its changeset to `main`, run `make release-npm` from the root. [Release workflow](../../docs/sdk-generation.md#publish-the-sdk-and-cli)

## Structured chat and recovery

The plain chat method sends `stream: false` by default. The streaming method sends `stream: true`. Both reject a conflicting option before making a request. Completion callbacks require the plain method.

Create a fresh reader for each structured chat. Pass a JSON schema in `response_format` when you need specific fields.
Only Core deltas marked `structured_result` produce a validated value. Handle `blocked` as replacement text, clear drafts on any terminal event, and await successful completion before acting. Encode exact decimal values and integers outside the JavaScript safe range as strings.

```ts
import { StructuredOutputReader, streamChatWithAgentApiV1AgentsAgentIdChatPost } from "@es-agentflow/sdk";

const reader = new StructuredOutputReader();
for await (const event of streamChatWithAgentApiV1AgentsAgentIdChatPost({
  client, path: { agent_id: agentId },
  body: { message: "Return a JSON object with a summary.", response_format: { type: "json_object" }, structured_preview: true },
})) {
  const output = reader.read(event);
  if (output?.status === "preview") console.log(output.generation, output.fields);
  if (output?.status === "blocked") console.log(output.message);
  if (output?.status === "validated") console.log(output.value);
}
```

Draft fields can change or disappear during repair. Replace the draft when its generation changes. Core withholds previews when blocking response guardrails apply. Only the final answer belongs in history. Check the terminal run status before triggering side effects.

A lost chat stream can leave work running. Reconnect to the saved conversation with its ID and reuse one `ConversationRecovery` instance across reconnects. Feed each conversation event to `apply`, ignore duplicate events returning undefined and keep reading until `complete`. Sending the original message again may start another turn.
