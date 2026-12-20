import assert from "node:assert/strict";
import test from "node:test";
import { agentWire } from "./fixtures/sdk3-contract.ts";
import { listRuntimeAgents } from "../src/lib/runtime-agents.ts";

const endpoint = "https://example.test/proxy";
const signal = () => new AbortController().signal;

test("member agent lookup keeps the proxy prefix, exchanged token and display name fallback", async () => {
  const result = await listRuntimeAgents(endpoint, "scoped", signal(), async input => {
    const request = new Request(input);
    assert.equal(request.url, endpoint + "/api/v1/agents");
    assert.equal(request.headers.get("authorization"), "Bearer scoped");
    return Response.json([{ id: "1", name: "one", display_name: "One" }, { id: "2", name: "two" }]);
  });
  assert.deepEqual(result, [{ id: "1", name: "One" }, { id: "2", name: "two" }]);
});

test("expired runtime grant makes exactly one request", async () => {
  let calls = 0;
  await assert.rejects(listRuntimeAgents(endpoint, "expired", signal(), async () => {
    calls++;
    return Response.json({ detail: "expired" }, { status: 401 });
  }));
  assert.equal(calls, 1);
});

test("member list rejects malformed identities and discards a cancelled response", async () => {
  await assert.rejects(listRuntimeAgents(endpoint, "scoped", signal(), async () =>
    Response.json([{ name: "missing id" }])), /Invalid runtime agent/);
  const controller = new AbortController();
  await assert.rejects(listRuntimeAgents(endpoint, "scoped", controller.signal, async () => {
    controller.abort();
    return Response.json([]);
  }), { name: "AbortError" });
});

test("a full catalog response yields the expected selectable member agents", async () => {
  const catalog = [
    agentWire({ id: "scoped-id", name: "scoped-name", display_name: "Scoped Agent" }),
    agentWire({ id: "other-id", name: "other-name" }),
  ];
  const calls: string[][] = [];
  const send: typeof fetch = async (input, init) => {
    const request = new Request(input, init);
    calls.push([request.method, request.url, request.headers.get("authorization") ?? ""]);
    return Response.json(catalog);
  };
  assert.deepEqual(await listRuntimeAgents(endpoint, "scoped", signal(), send), [
    { id: "scoped-id", name: "Scoped Agent" },
    { id: "other-id", name: "other-name" },
  ]);
  assert.deepEqual(calls, [["GET", endpoint + "/api/v1/agents", "Bearer scoped"]]);
});

test("a rejected scope exchange refreshes once and verifies the returned tenant before listing agents", async () => {
  const { createStandaloneAccess } = await import("../src/lib/standalone-access.ts");
  const refreshes: boolean[] = [], tokens: (string | null)[] = [];
  let lists = 0;
  const leaf = { provider: "standalone", scope_type: "team", scope_id: "team-one" };
  const access = createStandaloneAccess(endpoint, async refresh => {
    refreshes.push(Boolean(refresh));
    return refresh ? "fresh" : "old";
  }, async () => { lists++; return []; }, async (input, init) => {
    const request = new Request(input, init);
    assert.equal(request.method, "POST");
    assert.equal(request.url, endpoint + "/api/v1/auth/runtime/exchange");
    assert.equal(request.headers.get("x-agentflow-scope-id"), leaf.scope_id);
    tokens.push(request.headers.get("authorization"));
    if (tokens.length === 1) return Response.json({}, {status: 401});
    return Response.json({
      tenant: "wrong-tenant", accessToken: "scoped",
      scopedContext: {scopePath: [{provider: leaf.provider, scopeType: leaf.scope_type, scopeId: leaf.scope_id}]},
    });
  });
  await assert.rejects(access.openMemberScope("original-tenant", [{
    ref: leaf, disabled: false, display_name: "Team", parent_ref: null,
  }], signal(), {legacy:true,truncated:false,items:[],levels:[{id:leaf.scope_type,label:"Team",parent_level_id:null,can_enter:true}]}), /did not match/);
  assert.deepEqual(refreshes, [false, true]);
  assert.deepEqual(tokens, ["Bearer old", "Bearer fresh"]);
  assert.equal(lists, 0);
});
