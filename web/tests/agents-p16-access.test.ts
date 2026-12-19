// P16 · Permission, scope and feature variants: the derivation every scene's gate follows.
import assert from "node:assert/strict";
import test from "node:test";
import { accessMessages, accessOf, canManageAgents, fullAccess, hiddenSections, readOnlyReason, restrictCatalog, systemEditLocked, withAccess } from "../src/lib/agents/access.ts";
import { tokenGrants } from "../src/lib/agents/grant.ts";
import type { AgentCatalog, AgentSummary } from "../src/lib/agents.ts";

const row = (over: Partial<AgentSummary> = {}): AgentSummary => ({ id: "a", name: "Agent", description: "", kind: "specialist", available: true, availabilitySetAt: "Tenant", createdAt: "Tenant", editable: true, ...over });
const catalog = (): AgentCatalog => ({ agents: [row(), row({ id: "m", kind: "main" })], context: { workspace: "w", product: "p", scope: "Tenant" }, permissions: { create: true, availability: true } });
const viewer = { manage: false, knowledgeBases: true };

const jwt = (claims: unknown) => ["e30", Buffer.from(JSON.stringify(claims)).toString("base64url"), "signature"].join(".");
test("a token's grants are read from every place Core reads them", () => {
  // Core: app/middleware/auth0_middleware.py `_extract_token_scopes`.
  assert.deepEqual(tokenGrants(jwt({ scope: "openid  profile agentflow:admin" })), ["openid", "profile", "agentflow:admin"]);
  assert.deepEqual(tokenGrants(jwt({ permissions: ["agentflow:admin", " tools:write ", ""] })), ["agentflow:admin", "tools:write"]);
  // A namespaced permissions claim, whatever the namespace: the app cannot know which one Core is configured with.
  assert.deepEqual(tokenGrants(jwt({ "https://claims.example.com/permissions": ["agentflow:admin"] })), ["agentflow:admin"]);
  assert.deepEqual(tokenGrants(jwt({ "https://tokens.example.com/permissions": ["a"], "https://example.compermissions": ["b"] })), ["a", "b"]);
  // A custom claim object, whatever its key.
  assert.deepEqual(tokenGrants(jwt({ agentflow: { permissions: ["agentflow:admin"] }, fabrikam: { permissions: ["x"] } })), ["agentflow:admin", "x"]);
  // All of them together, each grant once.
  assert.deepEqual(tokenGrants(jwt({ scope: "a b", permissions: ["b", "c"], "https://n/permissions": ["d"], custom: { permissions: ["a", "e"] } })), ["a", "b", "c", "d", "e"]);
  // A token that carries none is known to grant nothing: that is not "cannot tell".
  assert.deepEqual(tokenGrants(jwt({ sub: "user", aud: ["api"], permissions: "agentflow:admin", scope: 7 })), []);
  // Text outside Latin-1 in the payload is read correctly.
  assert.deepEqual(tokenGrants(jwt({ name: "Zoë 測試", permissions: ["agentflow:admin"] })), ["agentflow:admin"]);
});
test("a token that cannot be read is not a token that grants nothing", () => {
  const part = (text: string) => ["e30", Buffer.from(text).toString("base64url"), "s"].join(".");
  for (const token of [undefined, null, "", "opaque-access-token", "a.b", "a.b.c.d", "e30..sig", "e30.not-base64!.sig", part("[1]"), part("\"text\""), part("{broken")]) assert.equal(tokenGrants(token), null, String(token));
});
test("management permission is Core's tenant-admin permission, exact or by wildcard; an unreadable token does not lock the user out", () => {
  // Core: app/endpoints/principal_guards.py `scope_values_include_scope`.
  for (const grants of [["agentflow:admin"], ["openid", "agentflow:admin"], ["agentflow:*"], ["agentflow:admin:*"]]) assert.equal(canManageAgents(grants), true, grants.join(" "));
  for (const grants of [[], ["openid", "profile", "email"], ["agentflow:branding:write"], ["agentflow:administrator"], ["admin"], ["agentflow:conversations:*"]]) assert.equal(canManageAgents(grants), false, grants.join(" "));
  // Only a token known not to carry the permission makes a viewer.
  assert.equal(canManageAgents(null), true);
  assert.equal(canManageAgents(tokenGrants("opaque-access-token")), true);
  assert.equal(canManageAgents(tokenGrants(jwt({ scope: "openid", permissions: ["agentflow:admin"] }))), true);
  assert.equal(canManageAgents(tokenGrants(jwt({ scope: "openid", "https://claims.example.com/permissions": ["agentflow:*"] }))), true);
  assert.equal(canManageAgents(tokenGrants(jwt({ scope: "openid profile email" }))), false);
});
test("without management permission every agent is read and none can be changed, created or switched", () => {
  const seen = restrictCatalog(catalog(), viewer);
  assert.deepEqual(seen.agents.map(agent => agent.editable), [false, false]);
  assert.deepEqual(seen.permissions, { create: false, availability: false });
  assert.equal(seen.agents.length, 2);
  // A manager's catalog is passed through as it was read.
  const original = catalog();
  assert.equal(restrictCatalog(original, fullAccess), original);
});
test("the repository of a workspace carries its access and restricts only the catalog read", async () => {
  let saves = 0;
  const repository = { mode: "live" as const, list: async (_signal?: AbortSignal) => catalog(), saveConfig: async () => { saves++; } };
  const wrapped = withAccess(repository, viewer);
  assert.deepEqual((await wrapped.list(new AbortController().signal)).permissions, { create: false, availability: false });
  assert.deepEqual(accessOf(wrapped), viewer);
  assert.equal(wrapped.mode, "live");
  // No operation is removed: a request the page should not have offered is Core's to refuse.
  await wrapped.saveConfig();assert.equal(saves, 1);
  // A repository that was given no access (preview data) is not restricted.
  assert.deepEqual(accessOf(repository), fullAccess);
  // For a manager with every feature on, nothing is wrapped: each operation is the repository's own function.
  const manager = withAccess({ ...repository, creationCatalog: async () => ["kb"] }, fullAccess);
  assert.equal(manager.list, repository.list);assert.equal(manager.saveConfig, repository.saveConfig);
  assert.deepEqual(Object.keys(manager).sort(), ["creationCatalog", "list", "mode", "saveConfig"]);
  assert.deepEqual(await manager.list(new AbortController().signal), catalog());
  // With Knowledge Bases off its creation catalog is never asked for; the other catalogs are.
  const asked: string[] = [], off = withAccess({ ...repository, creationCatalog: async (kind: string, _signal?: AbortSignal) => { asked.push(kind);return [kind]; } }, { manage: true, knowledgeBases: false });
  assert.deepEqual(await off.creationCatalog("knowledge-bases", new AbortController().signal), []);
  assert.deepEqual(await off.creationCatalog("tools", new AbortController().signal), ["tools"]);
  assert.deepEqual(asked, ["tools"]);
  assert.deepEqual((await off.list(new AbortController().signal)).permissions, { create: true, availability: true });
  // The access is fixed when the repository is made.
  const access = { manage: true, knowledgeBases: true }, later = withAccess(repository, access);
  access.manage = false;
  assert.equal(accessOf(later).manage, true);
});
test("one reason says why an agent cannot be changed here", () => {
  const at = (scope: string, access = fullAccess) => ({ scope, access });
  assert.equal(readOnlyReason(row(), at("Tenant")), null);
  assert.equal(readOnlyReason(row({ editable: false }), at("Connected product")), "Created in Tenant. Its settings can be changed there. Availability for Connected product is set in the agents list.");
  // The main agent has no availability setting to point to.
  assert.equal(readOnlyReason(row({ kind: "main", editable: false }), at("Connected product")), "Created in Tenant. Its settings can be changed there. The main agent is always on.");
  // A system agent before the user's own access, and that before where it was created.
  assert.equal(readOnlyReason(row({ kind: "system", editable: false }), at("Connected product", viewer)), accessMessages.system);
  assert.equal(readOnlyReason(row({ editable: false }), at("Connected product", viewer)), accessMessages.viewer);
  assert.equal(readOnlyReason(row({ editable: false }), at("Tenant", viewer)), accessMessages.viewer);
  assert.equal(readOnlyReason(row({ editable: false }), at("Tenant")), accessMessages.elsewhere);
  // The row's own words, exactly.
  assert.equal(accessMessages.system, "AgentFlow manages this agent’s settings.");
});
test("Edit is shown unavailable on a system agent only to a manager of a live workspace", () => {
  const system = row({ kind: "system", editable: false });
  assert.equal(systemEditLocked(system, fullAccess, "live"), true);
  assert.equal(systemEditLocked(system, viewer, "live"), false);
  assert.equal(systemEditLocked(system, fullAccess, "demo"), false);
  assert.equal(systemEditLocked(row(), fullAccess, "live"), false);
  assert.equal(systemEditLocked(null, fullAccess, "live"), false);
});
test("Knowledge Bases is the one section a workspace can turn off", () => {
  assert.deepEqual(hiddenSections(fullAccess), []);
  assert.deepEqual(hiddenSections({ manage: true, knowledgeBases: false }), ["knowledge-bases"]);
});

test("member agent reads omit the admin-only unavailable flag across catalog and resources",async()=>{
 const {fixtureSession}=await import("./fixtures/workspace-session.ts");
 const {sdkApiFixture,specialistId}=await import("./fixtures/sdk-agents-api.ts");
 const {createSdkAgentsRepository}=await import("../src/lib/sdk-agents-repository.ts");
 const api=sdkApiFixture();const client=fixtureSession({endpoint:"https://sdk.example.invalid",strategy:{headers:async()=>({Authorization:"Bearer synthetic-member"})} });
 const repository=createSdkAgentsRepository({client,providerId:"standalone",scope:null,fetch:api.fetcher,includeUnavailable:false});
 const signal=new AbortController().signal;await repository.list(signal);await repository.detail(specialistId,signal);await repository.resources(specialistId,signal);
 assert.equal(api.calls.some(call=>new URLSearchParams(call.search).get("include_unavailable")==="true"),false);
});
