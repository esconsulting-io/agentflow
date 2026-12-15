# AgentFlow TypeScript SDK

Install the Core release from public npm with `npm install @es-agentflow/sdk@core` after publication. Projects using the legacy `@useagentflow/sdk` can keep their GitHub Packages configuration while adopting the public SDK.

The package root exports generated API operations, request and response types, and the Fetch client. Pass a bearer token through the generated client's `auth` option. For an expiring user token, use the OAuth refresh hook:

```ts
import {
  authenticatedFetch, createClient, UserBearer,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
} from "@es-agentflow/sdk";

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

Call `controller.abort()` to disconnect. To stop work on the server, call `cancelConversationRunApiV1RunsRunIdCancelPost` with the run ID. The CLI installs separately as `@es-agentflow/cli@core`.

From the repository root, run `make cli-setup sdk-ts-test`. Run `make sdk-gen` after editing the API, then commit the spec and generated output. After merging a package change and its changeset to `main`, run `make release-npm` from the root. [Release workflow](../../docs/sdk-generation.md#publish-the-sdk-and-cli)
