// P07: the create sequence and its recovery without a browser, against the synthetic Core wire
// and the real installed SDK. Not connected verification.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import type { ModelInfo } from "../src/lib/responses/models.ts";
import { availability } from "../src/lib/agents/sdk-context.ts";
import { parseEffectiveConfig } from "../src/lib/responses/resources/admin_scopes.ts";
import type { ScopePath } from "../src/lib/responses/resources/admin_scopes.ts";
import type { AgentCreateOptions as SubAgentCreateOptions } from "../src/lib/responses/resources/agents.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { createCreationSession } from "../src/lib/agents/creation-session.ts";
import { checkUncertainCreation, createFromDraft, creationMessages, leaveCreationSetup, refusalReason, resumeCreationSetup, scopeSetupDone, scopeSetupPlan, setupFailure, unfinishedSetupEffect, unfinishedSetupSummary } from "../src/lib/agents/create.ts";
import p07 from "../src/lib/agents/scenes/p07.ts";
import type { CreationFlow } from "../src/lib/agents/create.ts";
import p01 from "../src/lib/agents/scenes/p01.ts";
import { agentScenes } from "../src/lib/agents/scenes/index.ts";
import { submitCreation } from "../src/lib/agents/scenes/operations.ts";
import { composeCreatePayload } from "../src/lib/agents/scenes/registry.ts";
import { WriteRejectedError, classifyWriteError } from "../src/lib/agents/write-outcome.ts";
import { productId, rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { seedCreationCatalogs } from "./fixtures/sdk/create.ts";
import { knowledgeBasePaging } from "./fixtures/sdk/resources.ts";
import { hierarchy } from "./fixtures/sdk-scope-directory.ts";

type Api = ReturnType<typeof sdkApiFixture>;
export async function setup(options: { prepare?: (api: Api) => void; scope?: string } = {}) {
  const api = sdkApiFixture();seedCreationCatalogs(api.state);hierarchy(api);options.prepare?.(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const scope: ScopePath | null = options.scope ? structuredClone(api.scopePaths.get(options.scope)!) : null;
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope, fetch: api.fetcher });
  await repository.list(new AbortController().signal);
  return { api, repository };
}
const signal = () => new AbortController().signal;
const writes = (api: Api, since = 0) => api.calls.slice(since).filter(call => call.method !== "GET" && !call.path.includes("effective-config")).map(call => `${call.method} ${call.path}`);
const payload = (overrides: Partial<SubAgentCreateOptions> = {}): SubAgentCreateOptions => ({ name: "Planner", description: "Plans.", parent_ids: [rootId], llm_config: { model: "model-ready" }, tool_ids: [], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], ...overrides });
const createPath = (_parent = rootId) => "POST /api/v1/agents";

// ---- Finding 2: knowledge bases beyond the first page ------------------------------------------
const bases = (count: number) => Array.from({ length: count }, (_, index) => ({ id: `b1000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `Base ${index + 1}`, description: "", available: true }));
test("p07/ creation offers every available knowledge base, past the SDK's first page of 100", async () => {
  const { api, repository } = await setup({ prepare: api => { api.state.catalogs.knowledgeBases.length = 0;api.state.catalogs.knowledgeBases.push(...bases(230));(api.state.catalogs.knowledgeBases[7] as { available: boolean }).available = false; } });
  const since = api.calls.length;
  const choices = await repository.creationCatalog("knowledge-bases", signal());
  assert.equal(choices.length, 229);
  assert.deepEqual([choices[0].label, choices.at(-1)!.label], ["Base 1", "Base 230"]);
  assert.equal(choices.some(item => item.label === "Base 8"), false, "a knowledge base unavailable in this scope is not offered");
  assert.equal(new Set(choices.map(item => item.id)).size, 229);
  const pages = api.calls.slice(since).filter(call => call.path === "/api/v1/knowledge-bases").map(call => new URLSearchParams(call.search).get("cursor"));
  assert.deepEqual(pages, [null, "after-100", "after-200"]);
});
test("p07/ the knowledge-base read fails when the cursor does not advance and follows a capped page size", async () => {
  const ignoring = await setup({ prepare: api => { api.state.catalogs.knowledgeBases.length = 0;api.state.catalogs.knowledgeBases.push(...bases(130));knowledgeBasePaging(api.state).ignoreCursor = true; } });
  await assert.rejects(ignoring.repository.creationCatalog("knowledge-bases", signal()), /did not advance/);
  const capped = await setup({ prepare: api => { api.state.catalogs.knowledgeBases.length = 0;api.state.catalogs.knowledgeBases.push(...bases(130));knowledgeBasePaging(api.state).cap = 50; } });
  assert.equal((await capped.repository.creationCatalog("knowledge-bases", signal())).length, 130);
});

// ---- Finding 1: the parent set Core accepts on create ------------------------------------------
test("p07/ the Core wire preserves empty and omitted parents and refuses a non-empty set without the path agent", async () => {
  const { api } = await setup();
  const post = (parent: string, body: object) => api.fetcher(`https://sdk.example.invalid/api/v1/agents`, { method: "POST", body: JSON.stringify(body) });
  const empty = await post(rootId, payload({ parent_ids: [] }));
  assert.equal(empty.status, 201);
  assert.deepEqual(api.state.configs[(await empty.json() as { id: string }).id].parent_ids, []);
  const elsewhere = await post(rootId, payload({ parent_ids: [specialistId] }));
  assert.equal(elsewhere.status, 201);assert.deepEqual(api.state.configs[(await elsewhere.json()).id].parent_ids,[specialistId]);
  assert.equal((await post(rootId, { ...payload(), parent_ids: null })).status, 422);
  // Omitted means the path agent; a set that includes it is accepted.
  const { parent_ids: _omitted, ...withoutParents } = payload();
  const created = await post(rootId, withoutParents);
  assert.equal(created.status, 201);
  assert.deepEqual((api.state.configs[(await created.json() as { id: string }).id] as { parent_ids?: string[] }).parent_ids, [rootId]);
  assert.equal((await post(specialistId, payload({ parent_ids: [specialistId] }))).status, 201);
});
test("p07/ a parentless create uses the main administration route and a parented create uses one of its parents", async () => {
  const { api, repository } = await setup();
  const since = api.calls.length;
  const parentless = await repository.createSpecialist(payload({ parent_ids: [] }));
  assert.deepEqual(writes(api, since), [createPath()]);
  assert.deepEqual(api.state.configs[parentless.id].parent_ids, []);
  assert.ok((await repository.list(signal())).agents.some(agent => agent.id === parentless.id));
  assert.deepEqual(await repository.readParents(parentless.id, signal()), []);
  const created = await repository.createSpecialist(payload({ parent_ids: [specialistId] }));
  assert.deepEqual(writes(api, since), [createPath(), createPath(specialistId)]);
  assert.deepEqual((api.state.configs[created.id] as { parent_ids?: string[] }).parent_ids, [specialistId]);
  // With the main agent among several parents, it is the path agent.
  const both = await repository.createSpecialist(payload({ name: "Second", parent_ids: [specialistId, rootId] }));
  assert.deepEqual(writes(api, since), [createPath(), createPath(specialistId), createPath()]);
  assert.deepEqual((api.state.configs[both.id] as { parent_ids?: string[] }).parent_ids, [specialistId, rootId]);
});

// ---- The flow: what each outcome is called ------------------------------------------------------
const model = (id: string) => ({ id, available: true, provider_accessible: true }) as ModelInfo;
const draft = (parents: string[] = ["root"]) => ({
  "config.identity": { name: "Planner", description: "Plans.", label: "", iconColor: null },
  "config.parents": parents, "config.model": "",
  "resources.skills": [], "resources.artifacts": [], "resources.tools": [], "resources.knowledge-bases": [],
  "resources.guardrails": { useDefaults: false, ids: [] },
});
function flowFor(options: { parents?: string[]; setup?: (id: string) => Promise<void> } = {}) {
  const session = createCreationSession();session.start(draft(options.parents));
  const sent: unknown[] = [];
  let reads = 0;
  const flow = {
    session, knowledgeBases: true, current: () => true, shownDefaults: null,
    repository: { creationModels: async () => { reads++;return [model("ready")]; }, creationGuardrails: async () => { reads++;return []; }, creationSpecialists: async () => { reads++;return []; } },
    submit: () => session.submit({ create: async values => { sent.push(composeCreatePayload([p01], values));return "new-id"; }, setup: () => options.setup ? [{ id: "p07.enable-scope", run: options.setup }] : [] }),
  } as unknown as CreationFlow;
  return { session, flow, sent, reads: () => reads };
}
test("p07/ Create with no parent submits an explicit empty parent set", async () => {
  const { flow, sent, session, reads } = flowFor({ parents: [] });
  const result = await createFromDraft(flow);
  assert.equal(result.kind, "created");
  assert.equal(sent.length, 1);assert.equal(reads(), 2);
  assert.deepEqual((sent[0] as SubAgentCreateOptions).parent_ids, []);
  assert.equal(session.snapshot().createdId, "new-id");
});
test("p07/ a failed setup step after the create is not reported as an uncertain create", async () => {
  const { flow, session, sent } = flowFor({ setup: async () => { throw Object.assign(new Error("refused"), { status_code: 400 }); } });
  const result = await createFromDraft(flow);
  // The agent exists and its ID is known: this is unfinished setup, never "may have been created".
  assert.equal(result.kind, "setup");
  assert.equal(session.snapshot().createdId, "new-id");assert.equal(session.snapshot().phase, "setup");
  assert.deepEqual(session.snapshot().pendingSteps, ["p07.enable-scope"]);
  assert.equal(sent.length, 1);
});

// ---- Scope setup: the writes, their order and what a retry sends ---------------------------------

const bindingPut = "PUT /api/v1/admin/scopes/resource-bindings";
const fullDraft = () => ({ ...draft([rootId]), "config.identity": { name: "Planner", description: "Plans.", label: "", iconColor: null } });
/** The app's own wiring: the real repository, the real registry and a creation session, at one scope. */
async function workspaceAt(scope: string | undefined, prepare?: (api: Api) => void) {
  const { api, repository } = await setup({ scope, prepare });
  const session = createCreationSession();session.start(fullDraft() as never);
  const path = scope ? api.scopePaths.get(scope)! : null;
  let live = true;
  const flow: CreationFlow = { session, repository, knowledgeBases: true, shownDefaults: null, current: () => live, submit: () => submitCreation(session, agentScenes, { scope: path, repository }) };
  return { api, repository, session, flow, leave() { live = false; } };
}
const bodies = (api: Api, since = 0) => api.calls.slice(since).filter(call => `${call.method} ${call.path}` === bindingPut).map(call => ({ scope: call.body.scope_id, action: call.body.binding_action, path: (call.body.path as unknown[]).length }));

test("p07/ the scope plan: none at tenant, one write at a product, two below it, named without IDs", async () => {
  const { api } = await setup();
  assert.deepEqual(scopeSetupPlan(null), []);
  assert.deepEqual(scopeSetupPlan(api.scopePaths.get(productId)!), [{ id: "p07.enable-scope", label: "Make it available at Connected product" }]);
  assert.deepEqual(scopeSetupPlan(api.scopePaths.get("squad-one")!), [{ id: "p07.suppress-root", label: "Make it unavailable across Connected product" }, { id: "p07.enable-scope", label: "Make it available at Tier 1" }]);
});
test("p07/ Create below a product sends one create, then suppresses the product, then enables the scope, and the kept row follows", async () => {
  const { api, flow, session, repository } = await workspaceAt("division-support");
  const since = api.calls.length;
  const result = await createFromDraft(flow);
  assert.equal(result.kind, "created");
  assert.deepEqual(writes(api, since), [createPath(), bindingPut, bindingPut]);
  const path = api.scopePaths.get("division-support")!.path;
  const identity = { provider_id: "standalone", resource_type: "sub_agent", resource_id: session.snapshot().createdId };
  const creation = { scoped_creation_scope_type: "division", scoped_creation_scope_id: "division-support" };
  assert.deepEqual(api.calls.slice(since).filter(call => call.method === "PUT").map(call => JSON.stringify(call.body)), [
    JSON.stringify({ ...identity, scope_type: "product", scope_id: productId, path: path.slice(0,1),
      binding_action: "remove", binding_document: { enabled: false, ...creation } }),
    JSON.stringify({ ...identity, scope_type: "division", scope_id: "division-support", path,
      binding_action: "add", binding_document: { enabled: true, scoped_creation: true, ...creation } }),
  ]);
  assert.deepEqual(session.snapshot().completedSteps, ["p07.suppress-root", "p07.enable-scope"]);
  // The row the repository keeps (shown if the list cannot be refreshed) is what a list read would say.
  const kept = await repository.knownAgent(session.snapshot().createdId!);
  assert.deepEqual([kept?.available, kept?.createdAt, kept?.availabilitySetAt, kept?.editable], [true, "Support", "Support", true]);
  assert.deepEqual(await repository.createdScopeSetup(kept!.id, signal()), ["p07.suppress-root", "p07.enable-scope"]);
});
test("p07/ a refused scope write is retried alone; the create is never sent again", async () => {
  const { api, flow, session } = await workspaceAt("division-support", api => api.failNth(bindingPut, 2, 403));
  const since = api.calls.length;
  assert.deepEqual(await createFromDraft(flow), { kind: "setup", message: null });
  assert.deepEqual([session.snapshot().phase, session.snapshot().completedSteps, session.snapshot().pendingSteps, session.snapshot().uncertainStep], ["setup", ["p07.suppress-root"], ["p07.enable-scope"], null]);
  // Create pressed again in this state is not a create: the flow refuses anything but a resume.
  assert.deepEqual(await createFromDraft(flow), { kind: "stale" });
  const retry = api.calls.length;
  const resumed = await resumeCreationSetup(flow);
  assert.equal(resumed.kind, "created");
  assert.deepEqual(writes(api, retry), [bindingPut]);assert.deepEqual(bodies(api, retry), [{ scope: "division-support", action: "add", path: 2 }]);
  assert.equal(writes(api, since).filter(call => call === createPath()).length, 1);
  // Nothing is left to resume.
  assert.deepEqual(await resumeCreationSetup(flow), { kind: "stale" });
});
test("p07/ a scope write with no definite answer is read before any retry: applied is not sent again, not applied is sent once", async () => {
  // Applied, answer lost.
  const applied = await workspaceAt(productId);
  let lost = false;
  applied.api.setBeforeRequest(async call => {
    if (lost || `${call.method} ${call.path}` !== bindingPut) return;
    lost = true;
    applied.api.state.effective.resource_bindings.push({ id: "b", provider: "standalone", scope_type: "product", scope_id: productId, resource_type: "sub_agent", resource_id: call.body.resource_id, binding_action: "add", binding_document: call.body.binding_document, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null });
    applied.api.failNth(candidate => candidate === call, 1, 503);
  });
  assert.deepEqual(await createFromDraft(applied.flow), { kind: "setup", message: null });
  assert.equal(applied.session.snapshot().uncertainStep, "p07.enable-scope");
  let since = applied.api.calls.length;
  assert.equal((await resumeCreationSetup(applied.flow)).kind, "created");
  assert.deepEqual(writes(applied.api, since), []);
  assert.ok(applied.api.calls.slice(since).some(call => call.path.includes("effective-config")));

  // Not applied; the check fails once (nothing is sent), then succeeds (one write).
  const dropped = await workspaceAt(productId, api => api.failNth(bindingPut, 1, 503));
  await createFromDraft(dropped.flow);
  dropped.api.failures.set("GET /api/v1/admin/scopes/effective-config", 503);
  since = dropped.api.calls.length;
  assert.deepEqual(await resumeCreationSetup(dropped.flow), { kind: "setup", message: creationMessages.setupCheckFailed });
  assert.deepEqual(writes(dropped.api, since), []);assert.equal(dropped.session.snapshot().uncertainStep, "p07.enable-scope");
  dropped.api.failures.delete("GET /api/v1/admin/scopes/effective-config");
  since = dropped.api.calls.length;
  assert.equal((await resumeCreationSetup(dropped.flow)).kind, "created");
  assert.deepEqual(writes(dropped.api, since), [bindingPut]);
});
test("p07/ setup stays with the context it started in: a later workspace cannot receive its writes or its result", async () => {
  const first = await workspaceAt("division-support", api => api.failNth(bindingPut, 1, 400));
  assert.deepEqual(await createFromDraft(first.flow), { kind: "setup", message: null });
  // The workspace moves to another scope: a new repository and a new session. The old flow is no longer current.
  // The move happens while the retry's first write is out (a retry started after it sends nothing: see below).
  const second = await workspaceAt(productId);
  const hold = first.api.hold(bindingPut), since = first.api.calls.length, other = second.api.calls.length;
  const late = resumeCreationSetup(first.flow);
  await hold.held;first.leave();hold.release();
  // Its result is dropped, and what it wrote went to the scope it was created at, through its own repository.
  assert.deepEqual(await late, { kind: "stale" });
  assert.deepEqual(bodies(first.api, since).map(body => body.scope), [productId, "division-support"]);
  assert.ok(first.api.calls.slice(since).filter(call => `${call.method} ${call.path}` === bindingPut).every(call => call.headers.get("x-agentflow-scope-id") === "division-support"));
  assert.deepEqual(writes(second.api, other), []);
  assert.equal(second.session.snapshot().phase, "idle");assert.equal(second.session.snapshot().createdId, null);
  // A retry started once the workspace has already moved on sends nothing at all.
  const third = await workspaceAt("division-support", api => api.failNth(bindingPut, 1, 400));
  await createFromDraft(third.flow);
  third.leave();
  const after = third.api.calls.length;
  assert.deepEqual(await resumeCreationSetup(third.flow), { kind: "stale" });
  assert.deepEqual(writes(third.api, after), []);
});
test("p07/ a create whose answer was lost sends no scope write until its ID is known, then sets up that ID", async () => {
  const { api, flow, session } = await workspaceAt(productId, api => api.failNth(createPath(), 1, 503));
  const since = api.calls.length;
  assert.equal((await createFromDraft(flow)).kind, "uncertain");
  assert.deepEqual(writes(api, since), [createPath()]);
  // The user confirms which agent it is: setup runs for it, and nothing is created.
  const result = await checkUncertainCreation(flow, specialistId);
  assert.equal(result.kind, "created");
  assert.deepEqual(writes(api, since), [createPath(), bindingPut]);
  assert.equal(api.calls.find(call => `${call.method} ${call.path}` === bindingPut)!.body.resource_id, specialistId);
  assert.equal(session.snapshot().createdId, specialistId);
});
test("p07/ leaving unfinished setup keeps the agent, sends nothing and closes creation", async () => {
  const { api, flow, session } = await workspaceAt(productId, api => api.failNth(bindingPut, 1, 503));
  await createFromDraft(flow);
  const id = session.snapshot().createdId, since = api.calls.length;
  assert.equal(leaveCreationSetup(session), id);
  assert.deepEqual(api.calls.slice(since), []);
  assert.deepEqual([session.snapshot().open, session.snapshot().phase, session.snapshot().createdId], [false, "idle", null]);
  assert.ok(id! in api.state.configs);
  assert.equal(leaveCreationSetup(session), null);
});
test("p07/ a setup step another scene registers runs before P07's scope writes", async () => {
  const { api, repository, session } = await workspaceAt(productId);
  const order: string[] = [];
  const earlier = { id: "P06", createSetup: () => [{ id: "p06.after-create", run: async () => { order.push("p06.after-create"); } }] };
  const scenes = agentScenes.map(scene => scene.id === "P06" ? { ...scene, ...earlier } : scene);
  const flow: CreationFlow = { session, repository, knowledgeBases: true, shownDefaults: null, current: () => true, submit: () => submitCreation(session, scenes, { scope: api.scopePaths.get(productId)!, repository }) };
  api.setBeforeRequest(async call => { if (`${call.method} ${call.path}` === bindingPut) order.push("p07.enable-scope"); });
  assert.equal((await createFromDraft(flow)).kind, "created");
  assert.deepEqual(order, ["p06.after-create", "p07.enable-scope"]);
});

// ---- The leave dialog's wording for unfinished setup (approved edit to P08's leaveDecision) --------
test("p07/ an uncertain guard's own leave text replaces the generated one only when it is the single blocking guard", async () => {
  const { leaveDecision } = await import("../src/lib/agents/scenes/p08.ts");
  const uncertain = { label: "the new agent", mode: () => "uncertain" as const };
  const own = { label: "the new agent’s scope setup", mode: () => "uncertain" as const, leave: { title: "Leave setup unfinished?", advice: "Planner was created, but its scope setup isn’t finished." } };
  // Without `leave`, exactly as before.
  assert.deepEqual(leaveDecision({ guards: [uncertain], stuck: false, target: "leave" }), { kind: "leave", canSave: false, primary: "leave", unsavable: [], title: "Leave without confirming?", advice: "The new agent may already have been created. Leave and check later, or stay.", unconfirmed: "Your last save couldn’t be confirmed. Discard your changes or keep editing." });
  const decided = leaveDecision({ guards: [own], stuck: false, target: "navigate" });
  assert.deepEqual([decided.kind, decided.primary, decided.title, decided.advice], ["leave", "leave", "Leave setup unfinished?", "Planner was created, but its scope setup isn’t finished."]);
  // Two uncertain guards: the generated text names both.
  const both = leaveDecision({ guards: [own, uncertain], stuck: false, target: "leave" });
  assert.deepEqual([both.title, both.advice], ["Leave without confirming?", "The new agent’s scope setup and the new agent may already have been created. Leave and check later, or stay."]);
  // With unsaved drafts, or a guard that is not uncertain, the dialog is the discard form and `leave` plays no part.
  assert.equal(leaveDecision({ guards: [own], stuck: false, target: "leave", drafts: true }).title, "Unsaved changes");
});

// ---- Review round 1: what counts as done, what a refusal says, and what unfinished setup leaves -------
test("p07/ a step counts as done only for the binding it writes: same scope, same action, and ownership for the scope's own", async () => {
  const { api } = await setup();
  const scope = api.scopePaths.get("division-support")!, id = "agent-1";
  const binding = (scopeType: string, scopeId: string, action: string, document: Record<string, unknown>, resource = id) => ({ id: `${scopeId}-${action}`, provider: "standalone", scope_type: scopeType, scope_id: scopeId, resource_type: "sub_agent", resource_id: resource, binding_action: action, binding_document: document, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null }) as never;
  const remove = binding("product", productId, "remove", { enabled: false }), add = binding("division", "division-support", "add", { enabled: true, scoped_creation: true });
  assert.deepEqual(scopeSetupDone(scope, [remove, add], id), ["p07.suppress-root", "p07.enable-scope"]);
  // Another binding at the same scopes is not the step: an "add" at the product, an availability switch
  // at the division (no ownership), a "remove" at the division, or the right bindings for another agent.
  assert.deepEqual(scopeSetupDone(scope, [binding("product", productId, "add", { enabled: true })], id), []);
  assert.deepEqual(scopeSetupDone(scope, [binding("division", "division-support", "add", { enabled: true })], id), []);
  assert.deepEqual(scopeSetupDone(scope, [binding("division", "division-support", "remove", { enabled: false, scoped_creation: true })], id), []);
  assert.deepEqual(scopeSetupDone(scope, [binding("product", productId, "remove", { enabled: false }, "other"), binding("division", "division-support", "add", { enabled: true, scoped_creation: true }, "other")], id), []);
  assert.deepEqual(scopeSetupDone(scope, [binding("division", "division-sales", "add", { enabled: true, scoped_creation: true })], id), []);
  assert.deepEqual(scopeSetupDone(null, [remove, add], id), []);
});
test("p07/ a Core refusal is said in sentences, whether its detail is a string or a validation list", () => {
  const refused = (status: number, detail: unknown) => Object.assign(new Error(typeof detail === "string" ? detail : JSON.stringify(detail)), { status_code: status, body: { detail } });
  assert.equal(refusalReason(refused(422, [{ type: "value_error", loc: ["body", "parent_ids"], msg: "Value error, parent_ids must contain at least one agent", input: [] }, { msg: "Field required" }, { msg: "Field required" }])), "Parent_ids must contain at least one agent. Field required.");
  assert.equal(refusalReason(refused(422, "parent_ids must include the parent agent from the request path")), "Parent_ids must include the parent agent from the request path.");
  assert.equal(refusalReason(new Error("Choose at least one parent agent.")), "Choose at least one parent agent.");
  assert.equal(refusalReason(refused(400, [{ unexpected: true }])), "");
});
test("p07/ a failed setup step says why by class, so a retry that cannot help is not offered silently", async () => {
  const partial = (cause: "rejected" | "unconfirmed", error: unknown) => ({ status: "partial" as const, completed: ["create"], failed: "p07.enable-scope", remaining: [], cause, error });
  const refused = (status: number) => Object.assign(new Error("Synthetic failure"), { status_code: status, body: { detail: "Synthetic failure" } });
  assert.equal(setupFailure(null), null);assert.equal(setupFailure({ status: "confirmed", value: "id" }), null);
  for (const status of [401, 403]) assert.deepEqual(setupFailure(partial("rejected", refused(status))), { kind: "not-permitted", message: "You don’t have permission to change scope settings here. Retrying won’t work until your access changes." });
  assert.deepEqual(setupFailure(partial("rejected", refused(400))), { kind: "invalid", message: "AgentFlow refused the step. Synthetic failure. Retrying sends it again unchanged." });
  assert.equal(setupFailure(partial("unconfirmed", refused(503)))?.kind, "no-answer");
  assert.deepEqual(setupFailure(partial("rejected", new WriteRejectedError("Scope setup can’t continue from here: the workspace it started in is gone."))), { kind: "other", message: "Scope setup can’t continue from here: the workspace it started in is gone." });
  // Through the real flow: a 403 on the scope write is a refusal the session keeps with its status.
  const { flow, session } = await workspaceAt(productId, api => api.failNth(bindingPut, 1, 403));
  await createFromDraft(flow);
  assert.equal(setupFailure(session.snapshot().lastOutcome)?.kind, "not-permitted");
});
test("p07/ what unfinished setup leaves is said for the step that is missing, and matches what the list then reads", async () => {
  const { api } = await setup();
  const division = api.scopePaths.get("division-support")!, product = api.scopePaths.get(productId)!;
  const open = (here: string) => `Planner stays available to the whole tenant, not only ${here}. It isn’t recorded as created at ${here}, so it can’t be edited from ${here}. Nothing else in this app can finish that later.`;
  const owned = "Planner is recorded as created at Support and can be edited there";
  assert.equal(unfinishedSetupEffect(null, "Planner", []), "");
  assert.equal(unfinishedSetupEffect(division, "Planner", ["p07.suppress-root", "p07.enable-scope"]), open("Support"));
  assert.equal(unfinishedSetupEffect(product, "Planner", ["p07.enable-scope"]), open("Connected product"));
  assert.equal(unfinishedSetupEffect(division, "Planner", ["p07.enable-scope"]), `${owned}, but it stays unavailable across Connected product, including Support. Its Available switch on the Agents list can make it available at Support.`);
  assert.match(unfinishedSetupEffect(division, "Planner", ["p07.suppress-root", "p07.enable-scope"], "p07.suppress-root"), /^It isn’t known whether the last step was saved\. If it wasn’t: Planner stays available to the whole tenant.* If it was: Planner is recorded as created at Support/);
  assert.match(unfinishedSetupEffect(division, "Planner", ["p07.enable-scope"], "p07.enable-scope"), /^It isn’t known whether Planner was made available at Support\. Planner is recorded as created at Support/);
  assert.equal(unfinishedSetupEffect(product, "Planner", ["p07.enable-scope"], "p07.enable-scope"), `It isn’t known whether the last step was saved. If it wasn’t: ${open("Connected product")}`);

  // The rows behind those sentences. First write refused: nothing saved, so tenant-wide and not this scope's own.
  const none = await workspaceAt("division-support", fixture => fixture.failNth(bindingPut, 1, 400));
  await createFromDraft(none.flow);
  let kept = await none.repository.knownAgent(none.session.snapshot().createdId!);
  assert.deepEqual([kept?.available, kept?.createdAt, kept?.availabilitySetAt, kept?.editable], [true, "Tenant", "Tenant", false]);
  // Second write refused: the product's binding already names the creation scope, so it is this scope's own and unavailable.
  const half = await workspaceAt("division-support", fixture => fixture.failNth(bindingPut, 2, 400));
  await createFromDraft(half.flow);
  kept = await half.repository.knownAgent(half.session.snapshot().createdId!);
  assert.deepEqual([kept?.available, kept?.createdAt, kept?.availabilitySetAt, kept?.editable], [false, "Support", "Connected product", true]);
  // At tenant scope there is no setup and the created row is editable there.
  const tenant = await workspaceAt(undefined);
  assert.equal((await createFromDraft(tenant.flow)).kind, "created");
  kept = await tenant.repository.knownAgent(tenant.session.snapshot().createdId!);
  assert.deepEqual([kept?.createdAt, kept?.editable], ["Tenant", true]);
});
test("p07/ leaving with a step unconfirmed sends nothing, reads nothing and closes creation; a busy setup cannot be left", async () => {
  const { api, flow, session } = await workspaceAt("division-support", fixture => fixture.failNth(bindingPut, 1, 503));
  await createFromDraft(flow);
  assert.equal(session.snapshot().uncertainStep, "p07.suppress-root");
  const id = session.snapshot().createdId, since = api.calls.length;
  assert.equal(leaveCreationSetup(session), id);
  assert.deepEqual(api.calls.slice(since), []);
  assert.equal(session.snapshot().open, false);
  // While a step is out, there is nothing to leave yet.
  let release!: () => void;
  const busy = await workspaceAt(productId, fixture => fixture.setBeforeRequest(async call => { if (`${call.method} ${call.path}` === bindingPut) await new Promise<void>(resolve => { release = resolve; }); }));
  const running = createFromDraft(busy.flow);
  while (!release) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(leaveCreationSetup(busy.session), null);
  assert.deepEqual(await resumeCreationSetup(busy.flow), { kind: "stale" });
  assert.equal(busy.session.snapshot().phase, "setup");
  release();
  assert.equal((await running).kind, "created");
});
test("p07/ a parent that is not an agent of this workspace is refused before any request", async () => {
  const { api, repository } = await setup();
  const since = api.calls.length;
  await assert.rejects(repository.createSpecialist(payload({ parent_ids: ["99999999-0000-4000-8000-000000000000"] })), (error: unknown) => error instanceof WriteRejectedError && /not available in this workspace/.test(error.message));
  assert.deepEqual(api.calls.slice(since), []);
});
test("p07/ creation is permitted at a scope only once that scope is resolved", () => {
  const permissions = p07.permissions!;
  assert.deepEqual(permissions({ scope: null } as never), {});
  assert.deepEqual(permissions({ scope: { resolved: false } } as never), {});
  assert.deepEqual(permissions({ scope: { resolved: true } } as never), { create: true });
});

// ---- Review round 2 ---------------------------------------------------------------------------------
test("p07/ a retry looks for the agent first: gone, it sends no scope write and closes the session; unreadable, it sends nothing", async () => {
  const { api, flow, session } = await workspaceAt("division-support", fixture => fixture.failNth(bindingPut, 1, 400));
  await createFromDraft(flow);
  const id = session.snapshot().createdId!;
  // The read that looks for it fails: nothing is sent and the setup is kept.
  api.failures.set(`GET /api/v1/agents/${rootId}/sub-agents`, 503);
  let since = api.calls.length;
  assert.deepEqual(await resumeCreationSetup(flow), { kind: "setup", message: creationMessages.setupCheckFailed });
  assert.deepEqual(writes(api, since), []);assert.equal(session.snapshot().phase, "setup");
  api.failures.delete(`GET /api/v1/agents/${rootId}/sub-agents`);
  // Deleted elsewhere: no binding is written for an agent that is gone, and there is nothing left to retry.
  api.state.subs.splice(api.state.subs.findIndex(agent => agent.id === id), 1);delete api.state.configs[id];api.state.parents.delete(id);
  since = api.calls.length;
  assert.deepEqual(await resumeCreationSetup(flow), { kind: "gone", message: creationMessages.gone });
  assert.deepEqual(writes(api, since), []);
  assert.deepEqual([session.snapshot().open, session.snapshot().createdId], [false, null]);
  assert.deepEqual(await resumeCreationSetup(flow), { kind: "stale" });
  assert.deepEqual(api.state.effective.resource_bindings.filter(binding => binding.resource_id === id), []);
});
test("p07/ the leave dialog's one sentence about the missing step", async () => {
  const { api } = await setup();
  const division = api.scopePaths.get("division-support")!, product = api.scopePaths.get(productId)!;
  assert.equal(unfinishedSetupSummary(null, "Planner", []), "");
  assert.equal(unfinishedSetupSummary(division, "Planner", ["p07.suppress-root", "p07.enable-scope"]), "Until it is, Planner is available to the whole tenant, not only Support.");
  assert.equal(unfinishedSetupSummary(product, "Planner", ["p07.enable-scope"]), "Until it is, Planner is available to the whole tenant, not only Connected product.");
  assert.equal(unfinishedSetupSummary(division, "Planner", ["p07.enable-scope"]), "Until it is, Planner is unavailable at Support.");
  assert.equal(unfinishedSetupSummary(division, "Planner", ["p07.enable-scope"], "p07.enable-scope"), "One step may not have been saved.");
});

test("creation at Lyon excludes its siblings and preserves the baseline in Austin", async () => {
  const {api,flow,session} = await workspaceAt("lyon", api => {
    const path = api.scopePaths.get("division-support")!;
    for (const [index,segment] of path.segments.entries()) {
      segment.ref.scope_type = segment.level_id = index ? "plant" : "region";
      segment.ref.scope_id = segment.value = index ? "lyon" : "europe";
      segment.display_name = index ? "Lyon" : "Europe";
      segment.parent_level_id = index ? "region" : null;
      segment.parent_value = index ? "europe" : null;
      segment.parent_ref = index ? path.segments[0].ref : null;
    }
    path.path = path.segments.map(segment => segment.ref);
    path.scope = path.path[1];
    api.scopePaths.set("lyon",path);
  });
  assert.equal((await createFromDraft(flow)).kind,"created");
  const writes = api.calls.filter(call => call.method === "PUT").map(call => call.body);
  assert.deepEqual(writes.map(row => [row.scope_type,row.scope_id,row.binding_action]), [
    ["region","europe","remove"],["plant","lyon","add"],
  ]);
  const enabled = (...ancestors:string[]) => {
    const effective = parseEffectiveConfig({
      ...api.state.effective,
      resource_bindings: api.state.effective.resource_bindings.filter(row => ancestors.includes(String(row.scope_id))),
    });
    return availability(session.snapshot().createdId!, effective, null).available;
  };
  assert.equal(enabled("europe","lyon"),true);
  assert.equal(enabled("europe","paris"),false);
  assert.equal(enabled("america","austin"),true);
});
