import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import worker from "../src/worker.ts";
import { isRuntimeConfig } from "../src/lib/runtime-config.ts";
import { authorizeHostedTenant, hostedTenantContext, hostedTenantDirectory, openTokenTenant } from "../src/lib/hosted-tenant.ts";
import { createSessionScopeDirectory } from "../src/lib/local-workspace.ts";
import { createSdkKbAvailabilityRepository } from "../src/lib/sdk-kb-availability.ts";
import { KbAvailabilityWriteError } from "../src/lib/kb-availability.ts";
import { kbCatalogWire } from "./fixtures/knowledge-base-catalog.ts";

const environment = {
  APP_PREVIEW_MODE: "false", AUTH_PROVIDER: "auth0", AUTH_REQUIRED: "true",
  AUTH0_DOMAIN: "login.example.invalid", AUTH0_CLIENT_ID: "site-client", AUTH0_AUDIENCE: "https://api.example.invalid",
  AGENTFLOW_API_URL: "https://api.example.invalid", AGENTFLOW_TENANT_MODE: "fixed", AGENTFLOW_TENANT: "fabrikam",
};
const request = (headers?: HeadersInit) => new Request("https://site.example.invalid/api/agentflow/api/v1/settings", { headers });

test("a live fixed-tenant site requires real Auth0, a valid tenant and no tenant switching", async () => {
  const config = await (await worker.fetch(new Request("https://site.example.invalid/api/runtime-config"), environment)).json();
  assert.equal(config.mode, "live");
  assert.equal(config.auth.required, true);
  assert.equal(config.agentflow.tenant, "fabrikam");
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
  assert.equal(calls[0].get("x-agentflow-tenant"), "fabrikam");
  assert.equal([...calls[0].keys()].some(key => key.startsWith("x-agentflow-scope-") || key.startsWith("snc-")), false);
  assert.equal((await worker.fetch(request(), environment)).status, 401);
  assert.equal(calls.length, 1);
});

function bareCore(tenant: string | null = "fabrikam") {
  const row = { ...kbCatalogWire(), owner_scope: null, scope_relation: "tenant" };
  const state = {
    paths: [] as string[], tenantName: "fabrikam", settings: 200, providersStatus: 200,
    providers: { providers: [] } as unknown, refusal: { detail: "Refused" } as unknown, row: row as Record<string, unknown>, writes: 0,
  };
  const fetcher: typeof fetch = async (input, init) => {
    const path = new URL(String(input instanceof Request ? input.url : input)).pathname; state.paths.push(path);
    if (path.endsWith("/settings")) return Response.json({ settings: {}, user_id: "real-actor", tenant_name: state.tenantName }, { status: state.settings });
    if (path.endsWith("/admin/scopes/providers")) return Response.json(state.providersStatus === 200 ? state.providers : state.refusal, { status: state.providersStatus });
    if (path.endsWith("/admin/scopes/effective-config")) return Response.json({ provider_id: "standalone", path: [], config: {}, sources: [], resource_bindings: [], resource_decisions: [], tool_decisions: [] }, { status: state.providersStatus });
    if (path.endsWith(`/knowledge-bases/${row.id}`)) {
      if (init?.method === "PATCH") { state.writes++; state.row = { ...state.row, ...JSON.parse(String(init.body)), updated_at: "2026-11-19T15:01:00.123456Z" }; }
      return Response.json(state.row);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };
  const client = fixtureSession({
    endpoint: "https://api.example.invalid", extra_headers: tenant ? { "x-agentflow-tenant": tenant } : {},
    strategy: { async headers() { return { Authorization: "Bearer actor" }; }, async refresh() {} },
  });
  return { state, fetcher, client, id: row.id };
}
const signal = () => new AbortController().signal;

test("Core alone admits a tenant admin of the pinned tenant to the flat site context", async t => {
  const core = bareCore(), { client } = core;
  t.mock.method(globalThis, "fetch", core.fetcher);
  assert.equal(hostedTenantContext(client), null);
  assert.equal(await authorizeHostedTenant(client, "fabrikam"), "admin");
  const context = hostedTenantContext(client)!;
  assert.equal(context.singleTenant, true);
  assert.equal(context.localDevelopment, undefined);
  assert.equal(context.path, null);
  assert.equal(context.provider.provider_id, "standalone");
  const directory = hostedTenantDirectory(client)!;
  assert.equal(await directory.resolve(context.provider, null, signal()), context);
  await assert.rejects(directory.resolve(context.provider, { provider: "standalone", scope_type: "team", scope_id: "forged" }, signal()), /no scope/);
  assert.deepEqual(core.state.paths, ["/api/v1/settings", "/api/v1/admin/scopes/providers"]);
  await assert.rejects(authorizeHostedTenant(client, "other"), /authenticated fixed-tenant/);
});

for (const [name, change, message] of [
  ["an unexplained refusal", { providersStatus: 403 }, /Refused/],
  ["a refusal for another reason than missing admin access", { providersStatus: 403, refusal: { code: "tenant_mapping_invalid", message: "Refused" } }, /./],
  ["an admin code on an answer that is not a refusal", { providersStatus: 503, refusal: { code: "tenant_admin_required", message: "Unavailable" } }, /./],
  ["an identity from another tenant", { tenantName: "other" }, /identity/],
  ["an expired sign-in", { settings: 401 }, /./],
  ["a sign-in refused by settings", { settings: 403 }, /./],
  ["an unavailable authority", { providersStatus: 503 }, /./],
  ["a sign-in that expires before the authority check", { providersStatus: 401 }, /./],
  ["an unreadable authority answer", { providers: { detail: "ok" } }, /could not be verified/],
] as const) test(`a fixed site refuses ${name} and drops the access it granted before`, async t => {
  const core = bareCore();
  t.mock.method(globalThis, "fetch", core.fetcher);
  await authorizeHostedTenant(core.client, "fabrikam");
  Object.assign(core.state, change);
  await assert.rejects(authorizeHostedTenant(core.client, "fabrikam"), message);
  assert.equal(hostedTenantContext(core.client), null);
  assert.equal(hostedTenantDirectory(core.client), null);
});

test("a fixed site reports a tenant member and gives them no admin context, even after it admitted an admin", async t => {
  const core = bareCore();
  t.mock.method(globalThis, "fetch", core.fetcher);
  await authorizeHostedTenant(core.client, "fabrikam");
  Object.assign(core.state, { providersStatus: 403, refusal: { code: "tenant_admin_required", message: "Tenant admin permission required for scope administration." } });
  assert.equal(await authorizeHostedTenant(core.client, "fabrikam"), "member");
  assert.equal(hostedTenantContext(core.client), null);
  assert.equal(hostedTenantDirectory(core.client), null);
});

test("a token opens its own tenant only when Core reports no hierarchy and no tenant was selected", async t => {
  const provider = { id: "standalone", provider_id: "standalone", label: "Organization", display_name: "Organization", description: null, levels: [], metadata: {} };
  const core = bareCore(null);
  t.mock.method(globalThis, "fetch", core.fetcher);
  const withHierarchy = bareCore(null).client;
  assert.equal(await openTokenTenant(withHierarchy, [provider], signal()), null);
  assert.equal(hostedTenantContext(withHierarchy), null);
  const selected = bareCore("fabrikam").client;
  assert.equal(await openTokenTenant(selected, [], signal()), null);
  assert.equal(hostedTenantContext(selected), null);
  assert.deepEqual(core.state.paths, []);
  const { client } = core;
  for (const refusal of [{ settings: 500 }, { settings: 401 }, { settings: 200, tenantName: "" }]) {
    Object.assign(core.state, refusal);
    await assert.rejects(openTokenTenant(client, [], signal()));
    assert.equal(hostedTenantContext(client), null);
  }
  core.state.tenantName = "fabrikam";
  assert.equal((await openTokenTenant(client, [], signal()))?.singleTenant, true);
  assert.equal(hostedTenantContext(client)?.path, null);
});

test("a flat tenant still asks Core for authority on every operation and passes a refusal on", async t => {
  const core = bareCore(null);
  t.mock.method(globalThis, "fetch", core.fetcher);
  const flat = (await openTokenTenant(core.client, [], signal()))!;
  const directory = createSessionScopeDirectory(core.client, core.client, core.fetcher);
  assert.deepEqual(await directory.providers(signal()), [flat.provider]);
  assert.equal(await directory.resolve(flat.provider, null, signal()), flat);
  await assert.rejects(directory.resolve(flat.provider, { provider: "standalone", scope_type: "team", scope_id: "forged" }, signal()), /no scope/);
  core.state.providersStatus = 403;
  const refused = (error: { status_code?: number }) => error.status_code === 403;
  await assert.rejects(directory.providers(signal()), refused);
  await assert.rejects(directory.resolve(flat.provider, null, signal()), refused);
});

test("knowledge base changes on Core alone use Core's authority and stop when the admin grant is revoked", async t => {
  for (const tenant of ["fabrikam", null]) {
    const core = bareCore(tenant);
    t.mock.method(globalThis, "fetch", core.fetcher);
    if (tenant) await authorizeHostedTenant(core.client, tenant);
    else await openTokenTenant(core.client, [], signal());
    const repository = createSdkKbAvailabilityRepository({ client: core.client, session: core.client, providerId: "standalone", scope: null, fetch: core.fetcher });
    const before = await repository.read(core.id, signal());
    assert.equal(before.canChange, true);
    const changed = await repository.change(before, false, signal());
    assert.equal(changed.current?.available, false);
    core.state.providersStatus = 403;
    await assert.rejects(repository.change(changed.current!, true, signal()), error => error instanceof KbAvailabilityWriteError && error.kind === "forbidden");
    assert.equal(core.state.writes, 1);
    core.state.providersStatus = 503;
    await assert.rejects(repository.read(core.id, signal()));
    assert.equal(core.state.paths.some(path => path.includes("/standalone/")), false);
    repository.retire();
  }
});
