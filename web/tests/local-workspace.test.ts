import assert from "node:assert/strict";
import { listAgentsApiV1AgentsGet } from "@es-agentflow/sdk";
import { scopedCoreSession } from "../src/lib/scoped-core-session.ts";
import { test } from "node:test";
import { isRuntimeConfig } from "../src/lib/runtime-config.ts";
import { createLocalWorkspace, createSessionScopeDirectory, localContext, localDirectory } from "../src/lib/local-workspace.ts";
import { localCoreTarget, localRuntimeConfig } from "../scripts/local-vite.ts";
import { hasSessionAuthorization } from "../src/lib/local-session.ts";

test("local workspace uses real SDK requests without credentials or identity/scope selection", async (t) => {
  const requests: Request[] = [];
  t.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    requests.push(new Request(input, init));
    return Response.json([]);
  });
  const workspace = createLocalWorkspace(localRuntimeConfig, "http://127.0.0.1:5173");
  const request = scopedCoreSession(workspace.agentflow, null)(new AbortController().signal);
  assert.deepEqual((await listAgentsApiV1AgentsGet(request())).data, []);
  assert.equal(requests.length, 1);
  assert.equal(new URL(requests[0].url).pathname, "/api/agentflow/api/v1/agents");
  assert.equal(requests[0].headers.has("authorization"), false);
  assert.equal([...requests[0].headers.keys()].some(key => key.startsWith("x-agentflow-")), false);
  assert.equal(workspace.signInClient, null);
  assert.equal(workspace.tenantAccess, undefined);
  assert.equal(workspace.scopeAdmin, undefined);
  assert.equal(hasSessionAuthorization(workspace.agentflow, new Headers()), true);
  assert.equal(hasSessionAuthorization({ endpoint: workspace.agentflow.endpoint, auth: { async headers() { return {}; }, async refresh() {} } }, new Headers()), false);
  assert.equal(await localDirectory.resolve(localContext.provider, null, new AbortController().signal), localContext);
  const directory = createSessionScopeDirectory(workspace.agentflow, workspace.agentflow);
  assert.deepEqual(await directory.providers(new AbortController().signal), [localContext.provider]);
  assert.equal(requests.length, 1);
});

test("local mode rejects remote origins and cannot add tenant switching or scopes", async () => {
  assert.equal(isRuntimeConfig(localRuntimeConfig), true);
  for (const agentflow of [
    { ...localRuntimeConfig.agentflow, tenantSwitching: true },
    { ...localRuntimeConfig.agentflow, scopes: ["agentflow:admin"] },
    { ...localRuntimeConfig.agentflow, tenantMode: "standalone" },
  ]) assert.equal(isRuntimeConfig({ ...localRuntimeConfig, agentflow }), false);
  assert.throws(() => createLocalWorkspace(localRuntimeConfig, "https://app.example.com"), /loopback/);
  for (const origin of ["https://127.0.0.1", "http://example.com", "http://127.0.0.1:8001/path", "http://user:secret@localhost:8001"]) {
    assert.throws(() => localCoreTarget(origin), /loopback/);
  }
  await assert.rejects(localDirectory.resolve(localContext.provider,
    { provider: "local", scope_type: "team", scope_id: "other" }, new AbortController().signal), /no scope/);
});
