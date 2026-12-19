import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import worker from "../src/worker.ts";
import { isRuntimeConfig } from "../src/lib/runtime-config.ts";
import { authorizeHostedTenant, hostedTenantContext, hostedTenantDirectory } from "../src/lib/hosted-tenant.ts";

const environment = {
  APP_PREVIEW_MODE: "false", AUTH_PROVIDER: "auth0", AUTH_REQUIRED: "true",
  AUTH0_DOMAIN: "login.example.invalid", AUTH0_CLIENT_ID: "site-client", AUTH0_AUDIENCE: "https://api.example.invalid",
  AGENTFLOW_API_URL: "https://api.example.invalid", AGENTFLOW_TENANT_MODE: "fixed", AGENTFLOW_TENANT: "esconsulting",
};
const request = (headers?: HeadersInit) => new Request("https://site.example.invalid/api/agentflow/api/v1/settings", { headers });

test("a live fixed-tenant site requires real Auth0, a valid tenant and no tenant switching", async () => {
  const config = await (await worker.fetch(new Request("https://site.example.invalid/api/runtime-config"), environment)).json();
  assert.equal(config.mode, "live");
  assert.equal(config.auth.required, true);
  assert.equal(config.agentflow.tenant, "esconsulting");
  assert.equal(config.agentflow.tenantSwitching, false);
  assert.equal(isRuntimeConfig(config), true);
  assert.equal(isRuntimeConfig({ ...config, auth: { ...config.auth, required: false } }), false);
  for (const override of [{ AGENTFLOW_TENANT: "" }, { AGENTFLOW_TENANT: "../other" }, { AUTH_REQUIRED: "false" }, { AGENTFLOW_TENANT_SWITCHING: "true" }]) {
    const result = await (await worker.fetch(new Request("https://site.example.invalid/api/runtime-config"), { ...environment, ...override })).json();
    assert.notEqual(result.mode, "live");
  }
});

test("the site Worker pins the tenant, strips scope and identity overrides, and preserves backend denial", async t => {
  const calls: Headers[] = [];
  t.mock.method(globalThis, "fetch", async (_input: unknown, init: RequestInit) => {
    calls.push(new Headers(init.headers));
    return Response.json({ detail: "The backend refused this identity" }, { status: 403 });
  });
  const result = await worker.fetch(request({ Authorization: "Bearer actor", "x-agentflow-tenant": "other", "snc-tenant": "another", "snc-userid": "forged", "x-agentflow-scope-provider": "standalone", "x-agentflow-scope-type": "team", "x-agentflow-scope-id": "elsewhere", "x-agentflow-scope-path": "[]" }), environment);
  assert.equal(result.status, 403);
  assert.equal(calls[0].get("authorization"), "Bearer actor");
  assert.equal(calls[0].get("x-agentflow-tenant"), "esconsulting");
  assert.equal([...calls[0].keys()].some(key => key.startsWith("x-agentflow-scope-") || key.startsWith("snc-")), false);
  assert.equal((await worker.fetch(request(), environment)).status, 401);
  assert.equal(calls.length, 1);
});

test("only a backend-verified tenant-wide identity receives the flat site context", async t => {
  let role = "admin", returnedTenant = "esconsulting";
  const paths: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname; paths.push(path);
    return Response.json(path.endsWith("/tenants") ? [{ tenant: "esconsulting", role }] : { settings: {}, user_id: "real-actor", tenant_name: returnedTenant });
  });
  const client = fixtureSession({ endpoint: "https://api.example.invalid", strategy: { async headers() { return { Authorization: "Bearer actor" }; }, async refresh() {} }, extra_headers: { "x-agentflow-tenant": "esconsulting" } });
    assert.equal(hostedTenantContext(client), null);
  await authorizeHostedTenant(client, "esconsulting");
  const context = hostedTenantContext(client)!;
  assert.equal(context.singleTenant, true);
  assert.equal(context.localDevelopment, undefined);
  assert.equal(context.path, null);
  assert.equal(context.provider.provider_id, "standalone");
  const directory = hostedTenantDirectory(client)!;
  assert.equal(await directory.resolve(context.provider, null, new AbortController().signal), context);
  await assert.rejects(directory.resolve(context.provider, { provider: "standalone", scope_type: "team", scope_id: "forged" }, new AbortController().signal), /no scope/);
  assert.deepEqual(paths, ["/api/v1/standalone/access/tenants", "/api/v1/settings"]);
  role = "member";
  await assert.rejects(authorizeHostedTenant(client, "esconsulting"), /tenant-wide/);
  assert.equal(hostedTenantContext(client), null);
  role = "admin"; returnedTenant = "other";
  await assert.rejects(authorizeHostedTenant(client, "esconsulting"), /identity/);
  assert.equal(hostedTenantContext(client), null);
  await assert.rejects(authorizeHostedTenant(client, "other"), /authenticated fixed-tenant/);
});
