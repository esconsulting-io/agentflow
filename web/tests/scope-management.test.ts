import assert from "node:assert/strict";
import test from "node:test";
import { createScopeAdmin, legacyGrantSource } from "../src/lib/standalone-access.ts";
import { sdkApiFixture } from "./fixtures/sdk-agents-api.ts";

const signal = new AbortController().signal;
const provider = sdkApiFixture().scopeProviders[0];
const path = [{ provider: "factory", scope_type: "region", scope_id: "eu" },
  { provider: "factory", scope_type: "plant", scope_id: "lyon" }];
function client(fetcher: typeof fetch) {
  return createScopeAdmin("https://example.invalid", async () => "token", "northwind", fetcher).management;
}

test("management accepts only missing-route responses or a matching empty capability document for compatibility", async () => {
  const calls: string[] = [];
  for (const [status, body] of [
    [401, {}], [403, {}], [404, { code: "scope_missing", detail: "Not Found" }],
    [404, { detail: "Unknown provider" }], [501, { code: "discovery_not_supported" }],
    [503, {}], [200, { provider_id: "other", operations: [], by_level: {} }],
    [200, { provider_id: provider.provider_id, operations: ["create"], by_level: {} }],
    [200, { provider_id: provider.provider_id, operations: [], by_level: { product: [] } }],
  ] as const) {
    await assert.rejects(client(async input => {
      calls.push(String(input));
      return Response.json(body, { status });
    }).support(provider, signal));
  }
  await assert.rejects(client(async () => { throw new TypeError("offline"); }).support(provider, signal));
  assert.ok(calls.every(url => url.endsWith("/admin/scopes/management?provider_id=standalone")));
  assert.equal(await client(async () => Response.json({ code: "not_found", detail: "Not Found", message: "Not Found" },
    { status: 404 })).support(provider, signal), null);
  assert.equal((await client(async () => Response.json({ provider_id: provider.provider_id, operations: [], by_level: {} }))
    .support(provider, signal))?.size, 0);
});

test("writes carry the full selected path and never refresh and replay after dispatch", async () => {
  const requests: object[] = [];
  const api = client(async (_, init) => {
    assert.equal(new Headers(init?.headers).get("x-agentflow-tenant"), "northwind");
    requests.push(JSON.parse(String(init?.body)));
    return Response.json({}, {status:401});
  });
  await assert.rejects(api.create("factory", "plant", "Nice", path.slice(0,1), signal), /refused/);
  await assert.rejects(api.rename(path, "Nice", 7, signal), /refused/);
  await assert.rejects(api.change(path, "ana", true, signal), /refused/);
  assert.deepEqual(requests, [{ provider_id:"factory", level:"plant", name:"Nice", parent_path:path.slice(0,1) },
    {path, name:"Nice", revision:7}, {path,subject:"ana"}]);
});

test("lookup rejects a mismatched tenant, subject, path or invented source", async () => {
  const reply = { tenant_name:"northwind", path, subject:"ana", direct:false, inherited_from:[path[0]], truncated:true };
  for (const patch of [{tenant_name:"foreign"}, {subject:"other"}, {path:path.slice(1)}, {inherited_from:[path[1]]}, {direct:1}]) {
    await assert.rejects(client(async () => Response.json({...reply,...patch})).lookup(path,"ana",signal));
  }
  assert.deepEqual(await client(async () => Response.json(reply)).lookup(path,"ana",signal), reply);
});

test("legacy inherited access uses the parent label when its display name is empty", () => {
  const parent = { ref: { provider: "standalone", scope_type: "division", scope_id: "delivery" },
    label: "Delivery", display_name: "" };
  const child = { ref: { provider: "standalone", scope_type: "team", scope_id: "support" },
    label: "Support", display_name: "Support" };
  const grant = { subject: "ana", scope_type: "division" as const, scope_id: "delivery" };
  assert.equal(legacyGrantSource([parent, child], [grant]), "Delivery");
  assert.equal(legacyGrantSource([{ ...parent, display_name: "Dispatch" }, child], [grant]), "Dispatch");
  assert.equal(legacyGrantSource([parent, child], []), undefined);
});
