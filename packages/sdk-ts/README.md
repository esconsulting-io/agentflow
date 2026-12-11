# AgentFlow TypeScript SDK

Install the Core release from public npm with `npm install @useagentflow/sdk@core` after publication. If your project sends the entire scope to GitHub Packages, migrate the other dependencies under that scope before removing the registry mapping and updating the lockfile. Existing releases remain available during migration.

The package root exports generated API operations, request and response types, and the Fetch client. Pass a bearer token through the generated client's `auth` option. For an expiring user token, use the OAuth refresh hook:

```ts
import {
  authenticatedFetch, createClient, UserBearer,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
} from "@useagentflow/sdk";

const bearer = new UserBearer({ token: accessToken, refresh_token: refreshToken, client_id: clientId });
const client = createClient({ baseUrl: endpoint, fetch: authenticatedFetch(bearer) });
const controller = new AbortController();
for await (const event of streamChatWithAgentApiV1AgentsAgentIdChatPost({
  client, path: {agent_id: agentId}, signal: controller.signal,
  body: {message: "Hello", message_id: crypto.randomUUID(), stream: true},
})) {
  console.log(event);
}
```

Call `controller.abort()` to disconnect. To stop work on the server, call `cancelConversationRunApiV1RunsRunIdCancelPost` with the run ID. The CLI installs separately as `@useagentflow/cli@core`.

From the repository root, run `make cli-setup sdk-ts-test`. Run `make sdk-gen` after editing the API, then commit the spec and generated output. [Release workflow](../../docs/sdk-generation.md)
