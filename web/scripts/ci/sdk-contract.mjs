import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createClient, getAgentApiV1AgentsAgentIdGet,
  updateAgentApiV1AgentsAgentIdPatch,
  completeMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdCompletePost,
} from "@es-agentflow/sdk";

const calls = [];
const client = createClient({ baseUrl: "https://contract-check.invalid", fetch: async (input, init) => {
  const request = new Request(input, init);
  calls.push({ method: request.method, path: new URL(request.url).pathname,
    body: request.body ? await request.json() : null });
  return Response.json(request.url.includes("oauth-flows") ? { status: "completed" } : { id: "contract-agent", revision: 1 });
} });
const options = { client, throwOnError: true };
const { data } = await getAgentApiV1AgentsAgentIdGet({ ...options, path: { agent_id: "contract-agent" } });
assert.equal(data.revision, 1, "The installed Core SDK must preserve agent revisions.");
await updateAgentApiV1AgentsAgentIdPatch({ ...options, path: { agent_id: "contract-agent" }, body: { available: true } });
await completeMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdCompletePost({
  ...options, path: { mcp_server_id: "server", flow_id: "flow" }, body: { code: "fixture", state: "fixture" },
});
assert.deepEqual(calls, [
  { method: "GET", path: "/api/v1/agents/contract-agent", body: null },
  { method: "PATCH", path: "/api/v1/agents/contract-agent", body: { available: true } },
  { method: "POST", path: "/api/v1/mcp-servers/server/oauth-flows/flow/complete", body: { code: "fixture", state: "fixture" } },
]);
const require = createRequire(import.meta.url);
const corePin = require("../../package.json").dependencies?.["@es-agentflow/sdk"];
assert.match(corePin ?? "", /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/, "Pin one exact published Core SDK version.");
const adapterManifest = require.resolve("@esconsulting-io/acorn-ui-agentflow/package.json");
const adapter = require(adapterManifest);
assert.ok(adapter.dependencies?.["@es-agentflow/sdk"] ?? adapter.peerDependencies?.["@es-agentflow/sdk"],
  "The installed Acorn adapter does not use the Core SDK. Adopt a published release that does; do not bypass this gate.");
assert.equal(createRequire(adapterManifest).resolve("@es-agentflow/sdk"), require.resolve("@es-agentflow/sdk"),
  "The app and the installed Acorn adapter must resolve one copy of the Core SDK.");
console.log("Installed Core SDK agent settings, MCP completion and Acorn dependency contracts passed. Connected testing remains required.");
