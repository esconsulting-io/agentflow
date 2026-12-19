import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { listAgentsApiV1AgentsGet } from "@es-agentflow/sdk";
import { scopedCoreSession } from "../src/lib/scoped-core-session.ts";
import { validateScopePath } from "../src/lib/scoped-sdk.ts";
import { sdkApiFixture, authorizedPath, rootId, specialistId, productId, otherProductId, ref } from "./fixtures/sdk-agents-api.ts";

function setup(scope = false, tenantAvailability = false) {
  const api = sdkApiFixture();
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: scope ? authorizedPath : null, tenantAvailability, fetch: api.fetcher });
  return { api, client, repository };
}
const signal = () => new AbortController().signal;
function ownership(scopeId = productId) { return { id: "owner", provider: "standalone", scope_type: "product", scope_id: scopeId, resource_type: "sub_agent", resource_id: specialistId, binding_action: "override", binding_document: { scoped_creation: true, scoped_creation_scope_type: "product", scoped_creation_scope_id: scopeId }, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null }; }

test("SDK repository combines real SDK root/specialist responses and does not confuse delegation with availability", async () => {
  const { repository, api } = setup();
  Object.assign(api.roots[0], { icon: 'ai-sparkle', icon_color: 'purple' });
  Object.assign(api.sub, { icon: 'group', icon_display: 'group', icon_color: 'blue', icon_url: '/specialist.png' });
  const catalog = await repository.list(signal());
  assert.equal(catalog.agents.length, 2);assert.equal(catalog.agents[0].kind, "main");
  const specialist = catalog.agents.find(item => item.id === specialistId)!;
  assert.equal(specialist.available, true);assert.equal(specialist.availabilitySetAt, "Tenant");assert.equal(specialist.editable, true);
  assert.equal(catalog.context.product, "Tenant");
  assert.equal(catalog.agents[0].icon, 'ai-sparkle');
  assert.deepEqual({ icon: specialist.icon, display: specialist.iconDisplay, color: specialist.iconColor, url: specialist.iconUrl },
    { icon: 'group', display: 'group', color: 'blue', url: '/specialist.png' });
});
test("SDK all-agent listing merges specialists by permanent identity and reserves Always on for MainAgent", async () => {
  const { repository, api } = setup();
  Object.assign(api.sub, { retrieval_mode: "both" });
  api.roots.unshift({ ...api.roots[0], id: specialistId, name: api.sub.name, display_name: api.sub.display_name });
  const catalog = await repository.list(signal());assert.equal(catalog.agents.length, 2);assert.equal(catalog.agents.filter(agent => agent.kind === "main").length, 1);assert.equal(catalog.agents.find(agent => agent.id === specialistId)?.kind, "specialist");
  const detail = await repository.detail(specialistId, signal());assert.deepEqual(detail.parents, ["SDK Coordinator"]);assert.deepEqual(await repository.readChildAgents(specialistId, signal()), []);
  assert.deepEqual((await repository.readChildAgents(rootId, signal())), ["SDK Specialist"]);
});
test("SDK scope ownership hides unrelated specialists and separates inherited settings from local availability", async () => {
  const { repository, api } = setup(true);
  let catalog = await repository.list(signal());assert.equal(catalog.agents.find(row => row.id === specialistId)?.editable, false);
  api.effective.resource_bindings.push(ownership());catalog = await repository.list(signal());assert.equal(catalog.agents.find(row => row.id === specialistId)?.editable, true);
  api.effective.resource_bindings.splice(0, 1, ownership(otherProductId));catalog = await repository.list(signal());assert.equal(catalog.agents.some(row => row.id === specialistId), false);
});
test("SDK detail mapping uses saved configuration and versioned prompt blocks rather than list hints", async () => {
  const { repository, api } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  assert.equal(detail.config.description, "Authoritative saved description");assert.equal(detail.config.model, "saved-provider-model");assert.equal(detail.config.reasoning, "High");assert.equal(detail.config.memory, "Custom");assert.equal(detail.instructions, "Authoritative saved instructions.");assert.equal(detail.instructionsEditable, true);
  assert.equal(api.calls.some(call => call.path === `/api/v1/agents/${specialistId}`), true);
  const before = api.calls.length;await assert.rejects(repository.detail("missing", signal()), /unavailable/);assert.equal(api.calls.length, before);
});
test("SDK config writes only changed supported fields and confirms independent saved state", async () => {
  const { repository, api } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  const saved = await repository.saveConfig(specialistId, { ...detail.config, name: "Renamed specialist", description: "Updated description", verbosity: "Concise" });
  assert.equal(saved.config.name, "Renamed specialist");assert.equal(saved.config.description, "Updated description");assert.equal(saved.config.verbosity, "Concise");
  const write = api.calls.find(call => call.method === "PATCH" && "description" in call.body)!;assert.deepEqual(write.body, { description: "Updated description", verbosity: "low" });
  assert.deepEqual(api.calls.find(call => "display_name_override" in call.body)?.body, { display_name_override: "Renamed specialist" });assert.equal(api.sub.label, "SDK Specialist");
  assert.equal(api.configs[specialistId].llm_config.temperature, 0.35);assert.equal(api.configs[specialistId].memory_policy.min_score, 0.4);
  // The draft's model, reasoning, approval and memory strings are projections of fields the edit-session slices own: a changed one writes nothing.
  const before = api.calls.filter(call => call.method !== "GET").length;
  await repository.saveConfig(specialistId, { ...saved.config, model: "Invented model", approval: "Always ask", memory: "Disabled" });
  assert.equal(api.calls.filter(call => call.method !== "GET").length, before);assert.equal(api.configs[specialistId].llm_config.model, "saved-provider-model");assert.equal(api.configs[specialistId].require_approval, false);
});
test("SDK instruction save carries prompt and block revisions and re-reads the accepted prompt", async () => {
  const { repository, api } = setup();await repository.list(signal());await repository.detail(specialistId, signal());
  const saved = await repository.saveInstructions(specialistId, "Updated instructions.");assert.equal(saved.instructions, "Updated instructions.");
  const write = api.calls.find(call => call.method === "PUT")!;assert.equal(write.body.expected_revision, 7);assert.equal(write.body.expected_catalog_revision, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");assert.deepEqual(write.body.block_mutations, [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Updated instructions." }]);
});
test("SDK memory changes preserve the latest unexposed nested policy fields", async () => {
  const { repository, api } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  api.configs[specialistId].memory_policy.min_score = 0.72;
  const saved = await repository.saveConfig(specialistId, detail.config, { memory_policy: { archival_auto_recall: true, conversation_auto_recall: true } });
  assert.equal(saved.config.memory, "Enabled");assert.equal(api.configs[specialistId].memory_policy.min_score, 0.72);assert.equal(api.configs[specialistId].memory_policy.archival_limit, 8);
});
test("SDK saves reject unconfirmed writes and stale prompt revisions rather than reporting success", async () => {
  const { repository, api } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());api.setWritesEnabled(false);
  await assert.rejects(repository.saveConfig(specialistId, { ...detail.config, description: "Unaccepted change" }), /could not be confirmed/);
  await assert.rejects(repository.saveInstructions(specialistId, "Unaccepted instructions"), /could not be confirmed/);
  // P09: a prompt revision moved by other blocks is rebased onto; instructions saved elsewhere (the block's own revision) are a conflict.
  api.setWritesEnabled(true);api.block.revision!++;
  await assert.rejects(repository.saveInstructions(specialistId, "Stale instructions"));assert.equal(api.block.body, "Authoritative saved instructions.");
});
test("SDK managed prompt blocks are readable but cannot be overwritten by the simple text editor", async () => {
  const { repository, api } = setup();api.block.source_kind = "managed_runtime";api.block.capabilities.can_edit = false;await repository.list(signal());const detail = await repository.detail(specialistId, signal());assert.equal(detail.instructionsEditable, false);
  await assert.rejects(repository.saveInstructions(specialistId, "Overwrite"), /managed and can’t be edited/);assert.equal(api.calls.some(call => call.method === "PUT"), false);
});
test("SDK assignment saves use IDs for same-name tools and preserve unrelated assignment fields", async () => {
  const { repository, api } = setup();await repository.list(signal());let resources = await repository.resources(specialistId, signal());
  assert.deepEqual(resources.tools.filter(item => item.assigned).map(item => item.id), ["90000000-0000-4000-8000-000000000011"]);
  resources = await repository.saveResources(specialistId, "tools", ["90000000-0000-4000-8000-000000000010"]);assert.deepEqual(resources.tools.filter(item => item.assigned).map(item => item.id), ["90000000-0000-4000-8000-000000000010"]);
  assert.deepEqual(api.calls.filter(call=>["PUT","DELETE"].includes(call.method)).map(call=>`${call.method} ${call.path}`),[`PUT /api/v1/agents/${specialistId}/tools/90000000-0000-4000-8000-000000000010`,`DELETE /api/v1/agents/${specialistId}/tools/90000000-0000-4000-8000-000000000011`]);
  await assert.rejects(repository.saveResources(specialistId, "tools", ["missing"]), /unavailable/);
});
test("SDK availability writes a scoped override and confirms it without changing delegation", async () => {
  const { repository, api } = setup(true);api.effective.resource_bindings.push(ownership());await repository.list(signal());
  const updated = await repository.setAvailability(specialistId, false);assert.equal(updated.available, false);assert.equal(updated.availabilitySetAt, "Connected product");
  const write = api.calls.find(call => call.method === "PUT")!;
  assert.equal(write.path, "/api/v1/admin/scopes/resource-bindings");assert.equal(write.body.resource_id, specialistId);assert.equal(write.body.scope_id, productId);assert.equal((write.body.binding_document as Record<string, unknown>).scoped_creation, true);assert.equal((write.body.binding_document as Record<string, unknown>).enabled, false);
  assert.equal(api.calls.some(call => call.path.endsWith("/enabled")), false);assert.equal(api.sub.enabled, false);
});
test("SDK read failures remain failures and a later successful catalog read can recover", async () => {
  const { repository, api } = setup();api.failures.set("GET /api/v1/agents", 503);await assert.rejects(repository.list(signal()));api.failures.clear();assert.equal((await repository.list(signal())).agents.length, 2);
  assert.equal(api.calls.filter(call => call.path === "/api/v1/agents").length, 2);
});
test("SDK operations receive combined abort signals and isolate selected scope headers", async () => {
  const { client, api } = setup();const controller = new AbortController();
  api.setBeforeRequest(async call => { assert.equal(call.signal?.aborted, false);controller.abort(); });
  await assert.rejects(listAgentsApiV1AgentsGet(scopedCoreSession(client, authorizedPath, api.fetcher)(controller.signal)()));assert.equal(api.calls[0].signal?.aborted, true);
  assert.equal(api.calls[0].headers.get("x-agentflow-scope-id"), productId);assert.deepEqual(JSON.parse(api.calls[0].headers.get("x-agentflow-scope-path")!), [{ provider: "standalone", scopeType: "product", scopeId: productId }]);
  assert.equal(Object.keys(client.transport.extra_headers).length, 0);
});
test("SDK scope validation rejects unresolved, mismatched, and inconsistent paths before use", () => {
  assert.deepEqual(validateScopePath(authorizedPath, "standalone", ref), authorizedPath);
  for (const candidate of [{ ...authorizedPath, resolved: false }, { ...authorizedPath, provider_id: "other" }, { ...authorizedPath, path: [] }]) assert.throws(() => validateScopePath(candidate, "standalone", ref), /authorized/);
  assert.throws(() => validateScopePath(authorizedPath, "standalone", { ...ref, scope_id: otherProductId }), /authorized/);
});

test("fixed-tenant availability uses the native agent field and confirms readback without scope writes", async () => {
  const { repository, api } = setup(false, true);
  assert.equal((await repository.list(signal())).permissions.availability, true);
  const saved = await repository.setAvailability(specialistId, false);
  assert.equal(saved.available, false);
  assert.equal((await repository.readAvailability(specialistId, signal())).available, false);
  assert.deepEqual(api.calls.filter(call => call.method === "PATCH").map(call => call.body), [{ available: false }]);
  assert.equal(api.calls.some(call => call.method === "PUT"), false);
  assert.equal((await setup().repository.list(signal())).permissions.availability, false);
});
