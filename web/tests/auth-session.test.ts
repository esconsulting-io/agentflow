import assert from "node:assert/strict";
import { test } from "node:test";
import { createAuthSession, safeReturnTo } from "../src/lib/auth-session.ts";
test('context callback preserves only registered Files, Wiki, About You and Brand deep links',()=>{const origin='https://app.example.invalid';for(const area of ['files','wiki','about-you','brand']){const path=`/context/${area}?tenant=verified-tenant&provider=standalone&scopeType=tenant#saved`;assert.equal(safeReturnTo(path,origin),path);assert.equal(safeReturnTo(`/context/${area}/unsupported`,origin),'/');assert.equal(safeReturnTo(`/context/${area}-copy`,origin),'/');}});
import type { RuntimeConfig } from "../src/lib/runtime-config.ts";
import type { Auth0ClientOptions, RedirectLoginOptions } from "@auth0/auth0-spa-js";

const config: RuntimeConfig = {
  app: { name: "AgentFlow", slug: "agentflow" }, mode: "live",
  auth: { provider: "auth0", required: true, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
    auth0: { domain: "login.example.com", clientId: "shared-client", audience: "https://api.example.com" } },
  agentflow: { enabled: true, proxyPath: "/api/agentflow", scopes: ["agentflow:admin", "email"] },
};
const origin = "https://app.example.com";
const noOidc = (): never => { throw new Error("Auth0 sign-in must not use the OIDC client"); };

test("Agent Configuration and Lab authentication preserves supported entry and record URLs", () => {
  for (const route of [
    "/configuration/agent", "/lab/analytics", "/lab/evals", "/lab/experiments",
    "/lab/experiments/session-42", "/lab/explorer", "/lab/explorer/conversation-42",
    "/lab/explorer/c/conversation-42",
    "/configuration/agents/new", "/configuration/agents/new/instructions",
  ]) {
    const path = `${route}?provider=standalone&scopeType=tenant&topicId=topic-42#summary`;
    assert.equal(safeReturnTo(path, origin), path);
  }
  for (const route of [
    "/configuration/agent/unsupported", "/lab/analytics/unsupported", "/lab/evals/unsupported",
    "/lab/unknown", "/lab/experiments/a%2Fb", "/lab/explorer/c/%", "/lab/explorer/c/a/b",
  ]) assert.equal(safeReturnTo(route, origin), "/", route);
});

test('Model Access authentication returns to the shipped tenant-global route with query and fragment',()=>{
  const path='/configuration/model-access?tenant=standalone_dev_a&provider=standalone&scopeType=tenant#providers';assert.equal(safeReturnTo(path,origin),path);
  assert.equal(safeReturnTo('/configuration/model-access/unsupported',origin),'/');assert.equal(safeReturnTo('/configuration/model-access-copy',origin),'/');
});
test('an explicit standalone organization hint belongs to one sign-in transaction and never becomes a fixed client authority',async()=>{
  const created:Auth0ClientOptions[]=[],redirects:RedirectLoginOptions[]=[];
  const session=createAuthSession(options=>{created.push(options);return{loginWithRedirect:async(options:RedirectLoginOptions={})=>{redirects.push(options);}};},noOidc);
  const location={origin,pathname:'/configuration/model-access',search:'?organization=org_UycKSn38VpyYxpmU&tenant=standalone_dev_a',hash:'#providers'};
  await session.signIn({...config,agentflow:{...config.agentflow,tenantMode:'standalone'}},location);
  assert.equal(redirects[0].authorizationParams?.organization,'org_UycKSn38VpyYxpmU');assert.equal(created[0].authorizationParams?.organization,undefined);assert.equal(redirects[0].appState.returnTo,location.pathname+location.search+location.hash);
  await session.signIn(config,location);assert.equal(redirects[1].authorizationParams?.organization,undefined);
  for(const search of ['?organization=unverified-name','?organization=org_UycKSn38VpyYxpmU&organization=org_S23mCwbYkB9tmmkx'])await assert.rejects(session.signIn({...config,agentflow:{...config.agentflow,tenantMode:'standalone'}},{...location,search}));
});

test("return destinations retain a known app route's query and fragment", () => {
  assert.equal(safeReturnTo("/?view=all#settings", origin), "/?view=all#settings");
  assert.equal(safeReturnTo("/./?filter=active#detail", origin), "/?filter=active#detail");
  const cost='/configuration/cost?tenant=verified-tenant&provider=standalone&scopeType=tenant&range=90d#budget';assert.equal(safeReturnTo(cost,origin),cost);
  assert.equal(safeReturnTo('/configuration/cost/unsupported',origin),'/');
});

test('Knowledge Bases sign-in preserves the exact route, scope, query and fragment',()=>{
  const path='/context/knowledge-bases?tenant=standalone_dev_a&provider=standalone&scopeType=tenant&filter=ready#files';
  assert.equal(safeReturnTo(path,origin),path);
  assert.equal(safeReturnTo('/context/knowledge-bases/unsupported',origin),'/');
});

test("guarded Agents return destinations retain context and reject unsupported record routes", () => {
  const id = "90000000-0000-4000-8000-000000000002";
  const path = `/configuration/agents/${id}/tools?provider=standalone&scopeType=product&scopeId=product&q=follow-up`;
  assert.equal(safeReturnTo(path, origin), path);
  assert.equal(safeReturnTo('/configuration/agents?provider=standalone&scopeType=tenant', origin), '/configuration/agents?provider=standalone&scopeType=tenant');
  assert.equal(safeReturnTo(`/configuration/agents/${id}/integrations`, origin), '/');
  assert.equal(safeReturnTo('/configuration/tools', origin), '/configuration/tools');
});

test("unsafe, auth, API, and unimplemented destinations fall back to the app root", () => {
  for (const destination of [
    null, undefined, "", "https://outside.example/", "//outside.example/", "/\\outside.example/",
    "/?q=\nvalue", "/?q=\tvalue", "/\u007f", "/auth/callback", "/auth/logout", "/login", "/logout",
    "/path/../auth/callback", "/auth/%63allback", "/%2foutside.example", "/api/runtime-config", "/agents",
  ]) assert.equal(safeReturnTo(destination, origin), "/", JSON.stringify(destination));
});

test("sign-in reuses a persistently cached shared client and preserves safe app state", async () => {
  const created: Auth0ClientOptions[] = [];
  const redirects: RedirectLoginOptions[] = [];
  const session = createAuthSession((options) => {
    created.push(options);
    return { loginWithRedirect: async (options: RedirectLoginOptions = {}) => { redirects.push(options); } };
  }, noOidc);
  const location = { origin, pathname: "/", search: "?view=all", hash: "#settings" };
  await session.signIn(config, location);
  await session.signIn(config, { ...location, pathname: "/auth/callback", search: "?code=not-preserved", hash: "" });
  assert.equal(created.length, 1, "one SDK client owns both redirect transactions");
  assert.equal(created[0]?.cacheLocation, "localstorage");
  assert.equal(created[0]?.useRefreshTokens, true);
  assert.equal(created[0]?.authorizationParams?.audience, "https://api.example.com");
  assert.equal(created[0]?.authorizationParams?.redirect_uri, `${origin}/auth/callback`);
  assert.equal(created[0]?.authorizationParams?.scope, "openid profile email agentflow:admin");
  assert.equal(created[0]?.authorizationParams?.organization, undefined);
  assert.deepEqual(redirects.map((request) => request.appState?.returnTo), ["/?view=all#settings", "/"]);
});

test("invalid auth setup cannot create a redirect client", async () => {
  const session = createAuthSession(() => { throw new Error("Client must not be constructed"); }, noOidc);
  await assert.rejects(session.signIn({ ...config, auth: { ...config.auth,
    auth0: { ...config.auth.auth0, audience: null } } }, { origin, pathname: "/", search: "", hash: "" }), /not configured/);
});

test("changing the environment cannot reuse the old client or its audience", () => {
  const session = createAuthSession((options) => ({ options, loginWithRedirect: async () => {} }), noOidc);
  const first = session.getClient(config, origin);
  const second = session.getClient({ ...config, auth: { ...config.auth,
    auth0: { ...config.auth.auth0, audience: "https://other-api.example.com" } } }, origin);
  assert.notEqual(first, second);
  assert.equal(second.options.authorizationParams?.audience, "https://other-api.example.com");
});

test("a rejected redirect can be retried through the same session", async () => {
  let fail = true;
  const session = createAuthSession(() => ({ loginWithRedirect: async () => {
    if (fail) throw new Error("redirect unavailable");
  } }), noOidc);
  const location = { origin, pathname: "/", search: "", hash: "" };
  await assert.rejects(session.signIn(config, location), /redirect unavailable/);
  fail = false;
  await session.signIn(config, location);
});

test('Usage callback preserves an accepted tenant/scope deep link and rejects unrelated Usage paths',()=>{const origin='https://app.example.invalid',path='/configuration/usage?tenant=verified-tenant&provider=standalone&scopeType=tenant#latency';assert.equal(safeReturnTo(path,origin),path);assert.equal(safeReturnTo('/configuration/usage/unsupported',origin),'/');});
