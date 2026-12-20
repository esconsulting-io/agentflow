import assert from "node:assert/strict";
import test from "node:test";
import { createStandaloneAccess, discoverTenants, legacyHierarchy } from "../src/lib/standalone-access.ts";

const signal = new AbortController().signal;
const endpoint = "https://example.invalid";

test("tenant discovery follows Core cursors and treats an empty page as authoritative", async () => {
  const paths: string[] = [];
  const admin = { tenant: "a", role: "admin" }, member = { tenant: "b", role: "member" };
  const items = await discoverTenants(async path => {
    paths.push(path);
    return Response.json(path === "/tenants" ? {items:[admin],next_cursor:1} : {items:[member],next_cursor:null});
  }, signal);
  assert.deepEqual(items, [admin, member]);
  assert.deepEqual(paths, ["/tenants", "/tenants?cursor=1"]);
  assert.deepEqual(await discoverTenants(async () => Response.json({items:[],next_cursor:null}),signal), []);
});

for (const status of [0, 401, 403, 404, 422, 501, 503]) {
  test(`discovery failure ${status || "offline"} never reaches the legacy directory`, async () => {
    const paths: string[] = [];
    const access = createStandaloneAccess(endpoint, async () => "signed-in", async () => [], async input => {
      paths.push(new URL(String(input)).pathname);
      if (!status) throw new TypeError("offline");
      return Response.json({code:"scope_missing", detail:"Not Found"}, {status, headers:{"Retry-After":"12"}});
    });
    const failure = status === 503 ? /after 12 seconds/ : status === 403 ? /don’t have access/ :
      status === 401 ? /session expired/ : status ? /Couldn’t load/ : /offline/;
    await assert.rejects(access.tenants(signal),failure);
    await assert.rejects(access.scopes("one",signal),failure);
    assert.deepEqual(paths, ["/api/v1/tenants","/api/v1/scopes"].flatMap(path => status === 401 ? [path,path] : [path]));
  });
}

test("only an unsupported directory tries legacy routes and a missing legacy route remains unsupported", async () => {
  const paths: string[] = [];
  const access = createStandaloneAccess(endpoint, async () => "signed-in", async () => [], async input => {
    const path = new URL(String(input)).pathname;
    paths.push(path);
    return path.includes("standalone") ? Response.json({detail:"Not Found"},{status:404})
      : Response.json({code:"discovery_not_supported"},{status:501});
  });
  await assert.rejects(access.scopes("one", signal), /not supported/);
  assert.deepEqual(paths, ["/api/v1/scopes","/api/v1/standalone/access/scopes"]);
});

test("a late tenant response cannot replace the next person's directory", async () => {
  const controller = new AbortController();
  const load = discoverTenants(async () => {
    controller.abort();
    return Response.json({items:[{tenant:"previous",role:"admin"}],next_cursor:null});
  },controller.signal);
  await assert.rejects(load,{name:"AbortError"});
});

test("legacy wording requires both the standalone provider and its entire hierarchy", () => {
  const levels = ["product", "division", "team"].map(id => ({ id }));
  assert.equal(legacyHierarchy({ provider_id: "standalone", levels }), true);
  assert.equal(legacyHierarchy({ provider_id: "other", levels }), false);
  assert.equal(legacyHierarchy({ provider_id: "standalone", levels: levels.slice(0, 1) }), false);
});

for (const [release, missing] of Object.entries({
  "v0.17.0.dev3": {
    tenants: '{"code":"not_found","message":"Not Found","request_id":"a46f116b-8cdc-48f9-8cef-9da2e1d72e97","details":null,"detail":"Not Found"}',
    scopes: '{"code":"not_found","message":"Not Found","request_id":"cde98c5f-5e86-434c-9626-c525acb922fb","details":null,"detail":"Not Found"}',
  },
  "v0.16.0rc1": {
    tenants: '{"code":"not_found","message":"Not Found","request_id":"8d4a4e7f-8ddf-456b-95b3-1778d3242454","details":null,"detail":"Not Found"}',
    scopes: '{"code":"not_found","message":"Not Found","request_id":"f105ca58-6be0-4307-9b0c-4c40c412637d","details":null,"detail":"Not Found"}',
  },
})) {
  test(`${release} missing routes fall back for tenants and scopes`, async () => {
    const paths: string[] = [];
    const tenants = [{ tenant: "one", role: "member" }];
    const levels = ["product", "division", "team"].map((id, index, ids) => ({
      id, label: id, parent_level_id: ids[index - 1] ?? null,
    }));
    const access = createStandaloneAccess(endpoint, async () => "signed-in", async () => [], async input => {
      const path = new URL(String(input)).pathname;
      paths.push(path);
      if (path === "/api/v1/tenants") return new Response(missing.tenants, { status: 404 });
      if (path === "/api/v1/scopes") return new Response(missing.scopes, { status: 404 });
      return Response.json(path.endsWith("/tenants") ? tenants : { levels, items: [] });
    });
    assert.deepEqual(await access.tenants(signal), tenants);
    assert.equal((await access.scopes("one", signal)).legacy, true);
    assert.deepEqual(paths, [
      "/api/v1/tenants", "/api/v1/standalone/access/tenants",
      "/api/v1/scopes", "/api/v1/standalone/access/scopes",
    ]);
  });
}

test("a disabled destination cannot be exchanged even when its level allows entry", async () => {
  const access = createStandaloneAccess(endpoint, async () => "signed-in", async () => [], async () => {
    assert.fail("unexpected runtime exchange");
  });
  const levels = [{ id: "area", label: "Area", can_enter: true, parent_level_id: null }];
  const items = [{
    ref: { provider: "places", scope_type: "area", scope_id: "area1" },
    display_name: "France", disabled: true, parent_ref: null,
  }];
  await assert.rejects(access.openMemberScope("factory", items, signal, {
    levels, items, legacy: false, truncated: false,
  }), /Choose an available scope/);
});
