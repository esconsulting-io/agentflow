import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import worker from "../src/worker.ts";
import {isRuntimeConfig} from '../src/lib/runtime-config.ts';

const live = {
  APP_PREVIEW_MODE: "false", AUTH_PROVIDER: "auth0", AUTH_REQUIRED: "true",
  AUTH0_AUDIENCE: "https://api.example.com", AUTH0_CLIENT_ID: "client",
  AUTH0_DOMAIN: "login.example.com", AGENTFLOW_API_URL: "https://api.example.com",
};
const request = (path: string, init?: RequestInit) => new Request(`https://app.example.com${path}`, init);
const authorized = { Authorization: "Bearer real-user-token" };

test('CLI discovery uses public environment settings and preserves the standalone tenant mode', async () => {
  const response = await worker.fetch(request('/.well-known/agentflow-cli.json'), { ...live, AGENTFLOW_TENANT_SWITCHING: 'true' });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(await response.json(), {
    version: 1, endpoint: 'https://app.example.com/api/agentflow',
    auth: { provider: 'auth0', domain: live.AUTH0_DOMAIN, client_id: live.AUTH0_CLIENT_ID, audience: live.AUTH0_AUDIENCE, scopes: [] },
    tenant_mode: 'standalone',
  });
  assert.equal((await worker.fetch(request('/.well-known/agentflow-cli.json'), {})).status, 503);
  assert.equal((await worker.fetch(request('/.well-known/agentflow-cli.json', { method: 'POST' }), live)).status, 405);
});

const oidc = {
  APP_PREVIEW_MODE: 'false', AUTH_PROVIDER: 'oidc', AGENTFLOW_API_URL: live.AGENTFLOW_API_URL,
  OIDC_ISSUER: 'https://sso.example.com/realms/acme', OIDC_CLIENT_ID: 'agentflow-web', OIDC_PROVIDER: 'keycloak',
};

test('an OIDC provider reaches the browser and the CLI with its issuer, and the audience stays optional', async () => {
  const read = async (extra = {}) => (await worker.fetch(request('/api/runtime-config'), { ...oidc, ...extra })).json();
  const config = await read();
  assert.equal(config.mode, 'live');assert.equal(isRuntimeConfig(config), true);
  assert.equal(config.auth.provider, 'oidc');
  assert.deepEqual(config.auth.oidc, { issuer: oidc.OIDC_ISSUER, clientId: 'agentflow-web', audience: null, provider: 'keycloak' });
  const discovery = await worker.fetch(request('/.well-known/agentflow-cli.json'), { ...oidc, OIDC_AUDIENCE: 'agentflow-api', AGENTFLOW_SCOPES: 'offline_access' });
  assert.deepEqual((await discovery.json()).auth,
    { provider: 'oidc', issuer: oidc.OIDC_ISSUER, client_id: 'agentflow-web', audience: 'agentflow-api', scopes: ['offline_access'] });
  assert.equal('oidc' in (await (await worker.fetch(request('/api/runtime-config'), live)).json()).auth, false);
});

test('live mode needs a complete OIDC provider with an https issuer, or http on a loopback host', async () => {
  const mode = async (extra: Record<string, string | undefined>) => {
    const config = await (await worker.fetch(request('/api/runtime-config'), { ...oidc, ...extra })).json();
    assert.equal(isRuntimeConfig(config), true);return config.mode;
  };
  for (const OIDC_ISSUER of ['https://login.example.com/', 'http://127.0.0.1:8080/realms/acme', 'http://localhost:8080']) assert.equal(await mode({ OIDC_ISSUER }), 'live', OIDC_ISSUER);
  for (const extra of [{ OIDC_ISSUER: undefined }, { OIDC_CLIENT_ID: '' }, { OIDC_PROVIDER: undefined }, { OIDC_PROVIDER: 'Key Cloak' },
    { AUTH_PROVIDER: 'auth0' }, { AUTH_PROVIDER: undefined }, { OIDC_ISSUER: 'sso.example.com' }, { OIDC_ISSUER: 'http://sso.example.com' },
    { OIDC_ISSUER: 'http://127.0.0.1.example.com' }, { OIDC_ISSUER: 'https://user:secret@sso.example.com' },
    { OIDC_ISSUER: 'https://sso.example.com/?realm=acme' }, { OIDC_ISSUER: 'https://sso.example.com/#acme' }]) {
    assert.equal(await mode(extra), 'setup_required', JSON.stringify(extra));
  }
});

test('AUTH0_* and OIDC_* settings together stop every route and name the variables, even when one is empty', async t => {
  const log = t.mock.method(console, 'error', () => {});
  for (const path of ['/api/runtime-config', '/.well-known/agentflow-cli.json', '/api/agentflow/api/v1/agents']) {
    const response = await worker.fetch(request(path, { headers: authorized }), { ...oidc, AUTH0_DOMAIN: '' });
    assert.equal(response.status, 500, path);
    const { error, detail } = await response.json();
    assert.equal(error, 'auth_settings_conflict');
    assert.match(detail, /^AUTH0_DOMAIN and OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_PROVIDER are both set\./);
    assert.equal(log.mock.calls.at(-1)?.arguments[0], detail);
  }
  const unused = await worker.fetch(request('/api/runtime-config'), { ...oidc, AUTH0_CLIENT_SECRET: 'unused' } as Parameters<typeof worker.fetch>[1]);
  assert.equal(unused.status, 500);
  assert.doesNotMatch(await unused.text(), /unused/);
});

test('an unrelated OIDC_* variable such as a Kubernetes service port does not stop an Auth0 site', async () => {
  const response = await worker.fetch(request('/api/runtime-config'), { ...live, OIDC_PORT: 'tcp://10.0.0.1:8080' } as Parameters<typeof worker.fetch>[1]);
  assert.equal((await response.json()).mode, 'live');
});

test('the claim namespace reaches the browser in one form and an invalid one blocks live mode',async()=>{
  const read=async(value?:string)=>(await worker.fetch(request('/api/runtime-config'),{...live,AUTH_CLAIM_NAMESPACE:value})).json();
  for(const value of ['https://tokens.example.com','https://tokens.example.com/']){
    const config=await read(value);assert.equal(config.mode,'live');assert.equal(config.auth.claimNamespace,'https://tokens.example.com/');assert.equal(isRuntimeConfig(config),true);
  }
  assert.equal('claimNamespace' in (await read()).auth,false);
  const invalid=await read('tokens.example.com');assert.equal(invalid.mode,'setup_required');assert.equal('claimNamespace' in invalid.auth,false);
});

test('standalone mode is explicit, browser-validated and rejects an unknown deployment mode',async()=>{
  const standalone=await (await worker.fetch(request('/api/runtime-config'),{...live,AGENTFLOW_TENANT_MODE:'standalone'})).json();
  assert.equal(standalone.mode,'live');assert.equal(standalone.agentflow.tenantMode,'standalone');assert.equal(isRuntimeConfig(standalone),true);
  assert.equal(isRuntimeConfig({...standalone,agentflow:{...standalone.agentflow,tenantMode:'arbitrary'}}),false);
  const invalid=await (await worker.fetch(request('/api/runtime-config'),{...live,AGENTFLOW_TENANT_MODE:'arbitrary'})).json();assert.equal(invalid.mode,'setup_required');
});

test('standalone proxy forwards the selected tenant for backend authorization without forwarding identity assertions',async t=>{
  const wire:Headers[]=[];
  t.mock.method(globalThis,'fetch',async(_url:URL,init:RequestInit)=>{wire.push(new Headers(init.headers));return Response.json({detail:'Backend verifies the signed grant'},{status:403});});
  const cases: {selected:string|null;identity:Record<string,string>}[] = [
    {selected:'standalone_dev_a',identity:{'x-agentflow-tenant':'standalone_dev_a'}},
    {selected:null,identity:{'snc-tenant':'standalone_dev_a'}},
    {selected:'standalone_dev_a',identity:{'x-agentflow-tenant':'standalone_dev_a','snc-tenant':'standalone_dev_b'}},
    {selected:'unknown-unlisted-tenant',identity:{'x-agentflow-tenant':'unknown-unlisted-tenant'}},
    {selected:null,identity:{}},
  ];
  for(const {selected,identity} of cases){
    const headers=new Headers({...authorized,'SNC-UserId':'forged-user','X-AgentFlow-Scope-Admin':'true','X-AgentFlow-Scope-Provider':'standalone',...identity});
    const response=await worker.fetch(request('/api/agentflow/api/v1/llm/config',{headers}),{...live,AGENTFLOW_TENANT_MODE:'standalone'});
    assert.equal(response.status,403);assert.equal(wire.at(-1)?.get('x-agentflow-tenant'),selected);assert.equal(wire.at(-1)?.get('snc-tenant'),null);assert.equal(wire.at(-1)?.get('snc-userid'),null);assert.equal(wire.at(-1)?.get('x-agentflow-scope-admin'),null);assert.equal(wire.at(-1)?.get('x-agentflow-scope-provider'),'standalone');
  }
  await worker.fetch(request('/api/agentflow/api/v1/standalone/access/tenants',{headers:authorized}),{...live,AGENTFLOW_TENANT_MODE:'standalone'});assert.equal(wire.at(-1)?.get('x-agentflow-tenant'),null);
});

test("deployment enables incoming cancellation signals and subrequest passthrough", () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
  const flags: string[] = config.compatibility_flags ?? [];
  for (const flag of ["enable_request_signal", "request_signal_passthrough"]) {
    assert.ok(flags.includes(flag), `Missing Worker compatibility flag: ${flag}`);
  }
  assert.equal(flags.includes("disable_request_signal"), false);
  assert.equal(flags.includes("no_request_signal_passthrough"), false);
});

test("runtime config defaults to setup; preview is explicit and disables API access", async () => {
  const missing = await (await worker.fetch(request("/api/runtime-config"), {})).json();
  assert.equal(missing.mode, "setup_required");
  const preview = await (await worker.fetch(request("/api/runtime-config"), { ...live, APP_PREVIEW_MODE: "true" })).json();
  assert.equal(preview.mode, "preview");
  assert.equal(preview.agentflow.enabled, false);
});

test("shared deployment is live without a fixed customer tenant or organization", async () => {
  const config = await (await worker.fetch(request("/api/runtime-config"), live)).json();
  assert.equal(config.mode, "live");
  assert.equal("tenant" in config.agentflow, false);
  assert.equal("organization" in config.auth.auth0, false);
});

test("live config omits upstream and rejects malformed configuration", async () => {
  const response = await worker.fetch(request("/api/runtime-config"), live);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const config = await response.json();
  assert.equal(config.mode, "live");
  assert.equal(JSON.stringify(config).includes("AGENTFLOW_API_URL"), false);
  for (const override of [
    { AUTH_REQUIRED: "false" }, { APP_PREVIEW_MODE: "typo" },
    { AUTH0_AUDIENCE: "" }, { AUTH_CALLBACK_PATH: "/" }, { AUTH_CALLBACK_PATH: "//evil.example.com" },
    { AUTH_CALLBACK_PATH: "/api/auth/callback" }, { AUTH0_DOMAIN: "https://login.example.com" },
    { AGENTFLOW_API_URL: "http://api.example.com" },
    { AGENTFLOW_API_URL: "http://api.example.com", AGENTFLOW_ALLOW_INSECURE_UPSTREAM: "1" },
    { AGENTFLOW_API_URL: "http://user:secret@api.example.com", AGENTFLOW_ALLOW_INSECURE_UPSTREAM: "true" },
    { AGENTFLOW_API_URL: "https://user:secret@api.example.com" },
    { AGENTFLOW_API_URL: "https://api.example.com/path?query=yes" },
    { AGENTFLOW_PROXY_PATH: "/api/runtime-config" }, { AGENTFLOW_PROXY_PATH: "/api/../proxy" },
  ]) {
    const result = await (await worker.fetch(request("/api/runtime-config"), { ...live, ...override })).json();
    assert.equal(result.mode, "setup_required", JSON.stringify(override));
  }
});

test("custom prefix routes real identity through an allowlist without tenant impersonation", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    assert.equal(url.href, "https://api.example.com/api/v1/agents?limit=2");
    const headers = new Headers(init.headers);
    assert.equal(headers.get("authorization"), authorized.Authorization);
    assert.equal(headers.get("if-match"), "3");
    assert.equal(headers.get("if-none-match"), 'W/"etag-1"');
    assert.equal(headers.get("if-modified-since"), "Wed, 21 Oct 2026 07:28:00 GMT");
    assert.equal(headers.get("x-agentflow-tenant"), null);
    assert.equal(headers.get("snc-userid"), null);
    assert.equal(headers.get("cookie"), null);
    assert.equal(headers.get("x-untrusted"), null);
    assert.equal(init.redirect, "manual");
    return new Response("upstream", { status: 403, headers: { "Set-Cookie": "session=secret" } });
  });
  const env = { ...live, AGENTFLOW_PROXY_PATH: "/api/backend" };
  const config = await (await worker.fetch(request("/api/runtime-config"), env)).json();
  assert.equal(config.agentflow.proxyPath, "/api/backend");
  const response = await worker.fetch(request("/api/backend/api/v1/agents?limit=2", {
    headers: { ...authorized, "x-agentflow-tenant": "other", "snc-userid": "admin", Cookie: "session=secret", "x-untrusted": "value", "If-Match": "3", "If-None-Match": 'W/"etag-1"', "If-Modified-Since": "Wed, 21 Oct 2026 07:28:00 GMT" },
  }), env);
  assert.equal(response.status, 403);
  assert.equal(await response.text(), "upstream");
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(upstream.mock.callCount(), 1);
});

test("proxy preserves complete and incomplete scope selections for backend validation", async (t) => {
  const selectedScope = {
    "X-AgentFlow-Scope-Provider": "standalone",
    "X-AgentFlow-Scope-Type": "product",
    "X-AgentFlow-Scope-Id": "54cd4c27-8bb2-414e-ad09-d788b19c11f6",
    "X-AgentFlow-Scope-Path": JSON.stringify([
      { provider: "standalone", scopeType: "product", scopeId: "54cd4c27-8bb2-414e-ad09-d788b19c11f6" },
    ]),
  };
  let forwarded = new Headers();
  t.mock.method(globalThis, "fetch", async (_url: URL, init: RequestInit) => {
    forwarded = new Headers(init.headers);
    return new Response(null, { status: 204 });
  });
  for (const selection of [selectedScope, { "X-AgentFlow-Scope-Provider": "standalone" }]) {
    const incoming = new Headers({
      ...authorized, ...selection, "Content-Type": "application/json",
      "x-agentflow-tenant": "foreign", "snc-userid": "admin", "X-AgentFlow-Scope-Admin": "true",
    });
    const response = await worker.fetch(request("/api/agentflow/api/v1/admin/budget", {
      method: "PUT", headers: incoming, body: '{"tenant_cap_usd":100,"reason":"Product budget"}',
    }), live);
    assert.equal(response.status, 204);
    for (const name of Object.keys(selectedScope)) assert.equal(forwarded.get(name), incoming.get(name), name);
    for (const name of ["x-agentflow-tenant", "snc-userid", "X-AgentFlow-Scope-Admin"]) assert.equal(forwarded.get(name), null, name);
  }
});

test("unavailable, unauthorized, unsupported, and traversal requests never reach upstream", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected I/O"); });
  assert.equal((await worker.fetch(request("/api/agentflow/api/v1/agents", { headers: authorized }), {})).status, 503);
  assert.equal((await worker.fetch(request("/api/agentflow/api/v1/agents", { headers: authorized }), { ...live, APP_PREVIEW_MODE: "true" })).status, 503);
  assert.equal((await worker.fetch(request("/api/agentflow/api/v1/agents"), live)).status, 401);
  assert.equal((await worker.fetch(request("/api/agentflow/api/v1/agents", { method: "OPTIONS", headers: authorized }), live)).status, 405);
  for (const path of ["/api/agentflow/no", "/api/other", "/api/agentflow/api/v1/agents/%2fadmin", "/api/agentflow/api/v1/agents/%5cadmin", "/api/agentflow/api/v1/%ZZ"]) {
    assert.equal((await worker.fetch(request(path, { headers: authorized }), live)).status, 404, path);
  }
  assert.equal(upstream.mock.callCount(), 0);
});

test("proxy preserves streaming status, handles transport failure, and propagates cancellation", async (t) => {
  const stream = new ReadableStream({ start(controller) { controller.enqueue(new TextEncoder().encode("data: hello\n\n")); controller.close(); } });
  const upstream = t.mock.method(globalThis, "fetch", async () => new Response(stream, { headers: { "Content-Type": "text/event-stream" } }));
  const response = await worker.fetch(request("/api/agentflow/api/v1/events", { headers: authorized }), live);
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  assert.equal(await response.text(), "data: hello\n\n");
  for (const status of [401, 403, 500]) {
    upstream.mock.mockImplementation(async () => new Response("upstream error", { status }));
    const failure = await worker.fetch(request("/api/agentflow/api/v1/agents", { headers: authorized }), live);
    assert.equal(failure.status, status);
    assert.equal(await failure.text(), "upstream error");
  }
  upstream.mock.mockImplementation(async () => { throw new Error("offline"); });
  assert.equal((await worker.fetch(request("/api/agentflow/api/v1/agents", { headers: authorized }), live)).status, 502);
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(worker.fetch(request("/api/agentflow/api/v1/agents", { headers: authorized, signal: controller.signal }), live), { name: "AbortError" });
});

test("proxy forwards mutation bodies and in-flight cancellation", async (t) => {
  const controller = new AbortController();
  t.mock.method(globalThis, "fetch", async (_url: URL, init: RequestInit) => {
    assert.equal(init.method, "POST");
    assert.equal(new Headers(init.headers).get("content-type"), "application/json");
    assert.equal(await new Response(init.body).text(), '{"name":"real product"}');
    controller.abort();
    assert.equal(init.signal?.aborted, true);
    throw new DOMException("Aborted", "AbortError");
  });
  await assert.rejects(worker.fetch(request("/api/agentflow/api/v1/standalone/products", {
    method: "POST", body: '{"name":"real product"}',
    headers: { ...authorized, "Content-Type": "application/json" }, signal: controller.signal,
  }), live), { name: "AbortError" });
});

// P16: the Knowledge Bases section of agents is this app's own configuration (Core has no such flag).
test("the Knowledge Bases feature is on unless the deployment sets it to false, and only then is it named", async () => {
  const read = async (extra: Record<string, string>) => await (await worker.fetch(request("/api/runtime-config"), { ...live, ...extra })).json() as { mode: string; agentflow: { features?: unknown } };
  const plain = await read({});
  assert.equal(plain.agentflow.features, undefined);
  for (const value of ["true", "", "0", "off", "no", "falsey"]) assert.deepEqual(await read({ AGENTFLOW_FEATURE_KNOWLEDGE_BASES: value }), plain, JSON.stringify(value));
  for (const value of ["false", " FALSE "]) assert.deepEqual((await read({ AGENTFLOW_FEATURE_KNOWLEDGE_BASES: value })).agentflow.features, { knowledgeBases: false }, value);
  const off = await read({ AGENTFLOW_FEATURE_KNOWLEDGE_BASES: "false" });
  assert.equal(off.mode, "live");assert.equal(isRuntimeConfig(off), true);
  assert.equal(isRuntimeConfig({ ...off, agentflow: { ...off.agentflow, features: { knowledgeBases: "no" } } }), false);
  assert.equal(isRuntimeConfig({ ...off, agentflow: { ...off.agentflow, features: [] } }), false);
  assert.equal(isRuntimeConfig({ ...off, agentflow: { ...off.agentflow, features: {} } }), true);
});

test("a notice is plain text off by default, and one the app cannot show blocks live mode instead of disappearing", async () => {
  const read = async (APP_NOTICE?: string) => (await worker.fetch(request("/api/runtime-config"), { ...live, APP_NOTICE })).json();
  for (const value of [undefined, "", "  "]) assert.equal("notice" in (await read(value)).app, false);
  const markup = "<b>Shared</b> & cleared daily";
  const shown = await read(` ${markup} `);
  assert.equal(shown.app.notice, markup);
  assert.equal(shown.mode, "live");
  assert.equal(isRuntimeConfig(shown), true);
  for (const value of ["x".repeat(301), "two\nlines"]) {
    const refused = await read(value);
    assert.equal(refused.mode, "setup_required");
    assert.equal("notice" in refused.app, false);
  }
  assert.equal(isRuntimeConfig({ ...shown, app: { ...shown.app, notice: "x".repeat(301) } }), false);
});

test("the chat workspace is opt-in and works only in the token's own tenant", async () => {
  const read = async (extra: Record<string, string>) => (await worker.fetch(request("/api/runtime-config"), { ...live, ...extra })).json();
  assert.equal("workspace" in (await read({})).agentflow, false);
  const chat = await read({ AGENTFLOW_WORKSPACE: "chat" });
  assert.equal(chat.mode, "live");
  assert.equal(chat.agentflow.workspace, "chat");
  assert.equal(isRuntimeConfig(chat), true);
  assert.equal(isRuntimeConfig({ ...chat, agentflow: { ...chat.agentflow, tenantSwitching: true } }), false);
  const refused: Record<string, string>[] = [{ AGENTFLOW_WORKSPACE: "" }, { AGENTFLOW_WORKSPACE: "Chat" },
    { AGENTFLOW_WORKSPACE: "chat", AGENTFLOW_TENANT_SWITCHING: "true" },
    { AGENTFLOW_WORKSPACE: "chat", AGENTFLOW_TENANT_MODE: "fixed", AGENTFLOW_TENANT: "acme" },
    { AGENTFLOW_WORKSPACE: "chat", AGENTFLOW_TENANT_MODE: "standalone" }];
  for (const extra of refused) assert.equal((await read(extra)).mode, "setup_required", JSON.stringify(extra));
});

test("standalone tenant switching forwards only a canonical selector with the bearer token", async () => {
  const original = globalThis.fetch;
  const captured: Headers[] = [];
  globalThis.fetch = async (_input, init) => {
    captured.push(new Headers(init?.headers));
    return Response.json([]);
  };
  try {
    const env = { ...live, AGENTFLOW_TENANT_SWITCHING: "true" };
    const config = await (await worker.fetch(request("/api/runtime-config"), env)).json();
    assert.equal(config.agentflow.tenantSwitching, true);
    const path = "/api/agentflow/api/v1/standalone/access/scopes";
    const selected = { ...authorized, "x-agentflow-tenant": "standalone_dev_b", "snc-userid": "forged", Cookie: "session=x" };
    assert.equal((await worker.fetch(request(path, { headers: selected }), env)).status, 200);
    assert.equal(captured[0].get("x-agentflow-tenant"), "standalone_dev_b");
    assert.equal(captured[0].get("authorization"), "Bearer real-user-token");
    assert.equal(captured[0].get("snc-userid"), null);
    assert.equal(captured[0].get("cookie"), null);
    assert.equal((await worker.fetch(request(path, { headers: { ...selected, "x-agentflow-tenant": "tenant_a, tenant_b" } }), env)).status, 400);
    assert.equal(captured.length, 1);
    await worker.fetch(request(path, { headers: selected }), live);
    assert.equal(captured[1].get("x-agentflow-tenant"), null);
  } finally { globalThis.fetch = original; }
});
