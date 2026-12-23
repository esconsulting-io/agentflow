import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import type { AgentSummary } from "../src/lib/agents.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { describeParentChange, hiddenParents, parentChoices, parentRefusal, parentResources, parentSummary } from "../src/lib/agents/relationships.ts";
import { WriteRejectedError, WriteUnconfirmedError, outcomeOf } from "../src/lib/agents/write-outcome.ts";
import { cancelMessage, listLabels } from "../src/lib/agents/immediate-saves.ts";
import { authorizedPath, productId, rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { savedParents, seedSpecialist, subAgentBinding } from "./fixtures/sdk/relationships.ts";

// P14 repository operations and pure helpers, against the synthetic wire fixture and the installed SDK.
const billingId = "90000000-0000-4000-8000-000000000021", researchId = "90000000-0000-4000-8000-000000000022";
const subPath = `/api/v1/agents/${specialistId}`;
const signal = () => new AbortController().signal;
async function setup(scoped = false, prepare?: (api: ReturnType<typeof sdkApiFixture>) => void) {
  const api = sdkApiFixture();
  seedSpecialist(api.state, { id: billingId, name: "Billing Specialist" });seedSpecialist(api.state, { id: researchId, name: "Research Specialist" });prepare?.(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: scoped ? authorizedPath : null, fetch: api.fetcher });
  await repository.list(signal());
  return { api, repository };
}
test('reset deletes only the agent override and reads the inherited value back', async () => {
  const {api,repository} = await setup(true);
  await repository.setAvailability(billingId, false);
  const changed = await repository.setAvailability(specialistId, false);
  assert.equal(changed.availabilitySource?.local, true);
  const reset = await repository.setAvailability(specialistId, true, true);
  assert.equal(reset.available, true);
  assert.equal(reset.availabilitySource?.local, false);
  assert.equal(api.calls.filter(call => call.method === 'DELETE').length, 1);
  assert.equal((await repository.readAvailability(billingId, signal())).available, false);
  await assert.rejects(repository.setAvailability(specialistId, true, true));
  assert.equal(api.calls.filter(call => call.method === 'DELETE').length, 1);
});

const patches = (api: ReturnType<typeof sdkApiFixture>) => api.calls.filter(call => call.method === "PATCH");
const puts = (api: ReturnType<typeof sdkApiFixture>) => api.calls.filter(call => call.method === "PUT");

test("saveParents writes the complete parent set in one request and confirms it by a read", async () => {
  const { api, repository } = await setup();
  assert.deepEqual((await repository.saveParents(specialistId, [rootId, billingId])).sort(), [rootId, billingId].sort());
  assert.deepEqual(puts(api).map(call => [call.path, call.body]), [[`/api/v1/agents/${billingId}/sub-agents/${specialistId}`, {}]]);
  assert.ok(api.calls.findLastIndex(call => call.method === "GET" && call.path === subPath) > api.calls.findLastIndex(call => call.method === "PUT"), "a read follows the write");
  // The repository's cached config is the confirming read, so a later detail read starts from it.
  assert.deepEqual((repository.cachedAgentConfig(specialistId) as { parent_ids: string[] }).parent_ids, [rootId, billingId]);
  assert.ok((await repository.readChildAgents(billingId, signal())).includes("SDK Specialist"));
  // Removing the final parent persists [], keeps the agent in the catalog, and leaves it editable.
  assert.deepEqual(await repository.saveParents(specialistId, []), []);
  assert.deepEqual(api.calls.filter(call=>call.method==="DELETE").map(call=>call.path),[`/api/v1/agents/${rootId}/sub-agents/${specialistId}`,`/api/v1/agents/${billingId}/sub-agents/${specialistId}`]);assert.deepEqual(savedParents(api.state, specialistId), []);
  assert.ok((await repository.list(signal())).agents.some(agent => agent.id === specialistId));
  assert.deepEqual(await repository.readParents(specialistId, signal()), []);
  assert.ok(!(await repository.readChildAgents(rootId, signal())).includes("SDK Specialist"));
  assert.deepEqual(await repository.deleteConsequences(rootId, signal()), { children: ["Billing Specialist", "Research Specialist"], orphaned: ["Billing Specialist", "Research Specialist"] });
  const detail = await repository.detail(specialistId, signal());
  await repository.saveConfig(specialistId, { ...detail.config, description: "Still editable without parents" });
  assert.equal((await repository.detail(specialistId, signal())).config.description, "Still editable without parents");
  assert.deepEqual(await repository.saveParents(specialistId, [rootId]), [rootId]);
});

test("saving a parent set preserves a relationship added since the caller read it", async () => {
  const { api, repository } = await setup();
  const expectedParents = await repository.readParents(specialistId, signal());
  api.configs[specialistId].parent_ids = [rootId, researchId];

  const outcome = await outcomeOf(() => repository.saveParents(specialistId, [rootId, billingId], expectedParents));

  assert.equal(outcome.status, "rejected");
  assert.deepEqual(savedParents(api.state, specialistId), [rootId, researchId]);
  assert.equal(api.calls.some(call => call.method === "PUT" || call.method === "DELETE"), false);
});

test("a writable child cannot be assigned from a read-only parent", async () => {
  const { api, repository } = await setup(true, fixture => {
    fixture.state.effective.resource_bindings.push(subAgentBinding({ scope_type: "product", scope_id: productId }, specialistId, "override", { scoped_creation: true, scoped_creation_scope_type: "product", scoped_creation_scope_id: productId }));
  });
  const outcome = await outcomeOf(() => repository.setChildAssignment(billingId, specialistId, true));

  assert.equal(outcome.status, "rejected");
  assert.deepEqual(savedParents(api.state, specialistId), [rootId]);
  assert.equal(puts(api).length, 0);
});

test("saveParents refuses a self parent, a duplicate and the main agent before anything is sent", async () => {
  const { api, repository } = await setup();
  for (const [id, ids, reason] of [[specialistId, [rootId, specialistId], /own parent/], [specialistId, [rootId, rootId], /once/], [rootId, [billingId], /specialist/]] as const) {
    const outcome = await outcomeOf(() => repository.saveParents(id, [...ids]));
    assert.equal(outcome.status, "rejected");assert.ok(outcome.status === "rejected" && outcome.error instanceof WriteRejectedError);
    assert.match((outcome as { error: Error }).error.message, reason);
  }
  assert.equal(patches(api).length, 0);assert.deepEqual(savedParents(api.state, specialistId), [rootId]);
});

test("saveParents reports a refusal, an unknown outcome and an unapplied write as different things", async () => {
  // Core refuses a relationship cycle with 409: rejected, and the SDK's error passes through.
  const cyclic = await setup(false, api => { (api.configs[billingId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, specialistId]; });
  const refused = await outcomeOf(() => cyclic.repository.saveParents(specialistId, [rootId, billingId]));
  assert.equal(refused.status, "rejected");assert.equal((refused as { error: { status_code: number } }).error.status_code, 409);
  assert.deepEqual(savedParents(cyclic.api.state, specialistId), [rootId]);
  // 5xx: the request left and nothing definite came back.
  const lost = await setup();lost.api.failNth(`PUT /api/v1/agents/${billingId}/sub-agents/${specialistId}`, 1, 503);
  const unknown = await outcomeOf(() => lost.repository.saveParents(specialistId, [rootId, billingId]));
  assert.equal(unknown.status, "unconfirmed");assert.equal((unknown as { observed?: unknown }).observed, undefined);
  // Accepted, but the confirming read failed: unconfirmed, and the write is in place.
  const unread = await setup();unread.api.failAfter({ write: `PUT /api/v1/agents/${billingId}/sub-agents/${specialistId}`, read: `GET ${subPath}` });
  const accepted = await outcomeOf(() => unread.repository.saveParents(specialistId, [rootId, billingId]));
  assert.equal(accepted.status, "unconfirmed");assert.equal((accepted as { observed?: unknown }).observed, undefined);
  assert.deepEqual(savedParents(unread.api.state, specialistId), [rootId, billingId]);
  // Answered, and the read shows the old set: unconfirmed, carrying what the read showed.
  const ignored = await setup();ignored.api.setWritesEnabled(false);
  const unapplied = await outcomeOf(() => ignored.repository.saveParents(specialistId, [rootId, billingId]));
  assert.equal(unapplied.status, "unconfirmed");assert.ok(unapplied.status === "unconfirmed" && unapplied.error instanceof WriteUnconfirmedError);
  assert.deepEqual((unapplied as { observed?: unknown }).observed, [rootId]);
  // A set the server stores in another order is the same set.
  const reordered = await setup();
  assert.deepEqual((await reordered.repository.saveParents(specialistId, [billingId, rootId])).sort(), [rootId, billingId].sort());
});

test("setAvailability writes an add or remove binding at the selected scope and keeps the binding's other facts", async () => {
  const owned = { scoped_creation: true, scoped_creation_scope_type: "product", scoped_creation_scope_id: productId };
  const { api, repository } = await setup(true, fixture => { fixture.state.effective.resource_bindings.push(subAgentBinding({ scope_type: "product", scope_id: productId }, specialistId, "override", owned)); });
  const off = await repository.setAvailability(specialistId, false);
  assert.equal(off.available, false);assert.equal(off.availabilitySetAt, "Connected product");
  assert.deepEqual(puts(api).map(call => [call.body.binding_action, call.body.binding_document, call.body.scope_type, call.body.scope_id, call.body.resource_type, call.body.resource_id]), [["remove", { ...owned, enabled: false }, "product", productId, "sub_agent", specialistId]]);
  const on = await repository.setAvailability(specialistId, true);
  assert.equal(on.available, true);assert.equal(puts(api).at(-1)!.body.binding_action, "add");assert.deepEqual(puts(api).at(-1)!.body.binding_document, { ...owned, enabled: true });
  // Still created here: the ownership facts survived both writes.
  assert.equal(on.editable, true);assert.equal(on.createdAt, "Connected product");
  // Never the specialist's delegation flag.
  assert.equal(api.calls.some(call => call.path.endsWith("/enabled")), false);assert.equal(api.sub.enabled, false);
});

test("an availability write that was answered but not applied carries the row the read showed", async () => {
  const { api, repository } = await setup(true);api.setWritesEnabled(false);
  const outcome = await outcomeOf(() => repository.setAvailability(specialistId, false));
  assert.equal(outcome.status, "unconfirmed");
  const observed = (outcome as { observed?: AgentSummary }).observed;
  assert.equal(observed?.id, specialistId);assert.equal(observed?.available, true);
  // An unread confirmation carries nothing, and readAvailability settles it without writing.
  const unread = await setup(true);unread.api.failAfter({ write: "PUT /api/v1/admin/scopes/resource-bindings", read: /effective-config/ });
  const accepted = await outcomeOf(() => unread.repository.setAvailability(specialistId, false));
  assert.equal(accepted.status, "unconfirmed");assert.equal((accepted as { observed?: unknown }).observed, undefined);
  const row = await unread.repository.readAvailability(specialistId, signal());
  assert.equal(row.available, false);assert.equal(row.availabilitySetAt, "Connected product");assert.equal(puts(unread.api).length, 1);
  // At tenant scope there is nowhere to save availability, so nothing is sent.
  const tenant = await setup();
  assert.equal((await outcomeOf(() => tenant.repository.setAvailability(specialistId, false))).status, "rejected");assert.equal(puts(tenant.api).length, 0);
});

const agent = (id: string, name: string, kind: AgentSummary["kind"] = "specialist"): AgentSummary => ({ id, name, description: "", kind, available: true, availabilitySetAt: "Tenant", createdAt: "Tenant", editable: true });
const agents = [agent("s", "Zed Specialist"), agent("b", "Billing"), agent("m", "Coordinator", "main"), agent("sys", "System Helper", "system"), agent("self", "This agent")];

test("parent choices leave out the agent itself and system agents, main agent first", () => {
  assert.deepEqual(parentChoices(agents, "self", []).map(item => item.name), ["Coordinator", "Billing", "Zed Specialist"]);
  // A system agent that is already a saved parent stays on show so it can be removed.
  assert.deepEqual(parentChoices(agents, "self", ["sys"]).map(item => item.name), ["Coordinator", "Billing", "System Helper", "Zed Specialist"]);
  // The agent itself is never a choice, even when saved state names it.
  assert.equal(parentChoices(agents, "self", ["self", "m"]).some(item => item.id === "self"), false);
});

test("the parent summary names what it can and counts what it cannot, never an ID", () => {
  assert.equal(parentSummary(agents, "self", []), "None");
  assert.equal(parentSummary(agents, "self", ["b", "m"]), "Coordinator, Billing");
  assert.equal(parentSummary(agents, "self", ["m", "self"]), "Coordinator");
  assert.equal(parentSummary(agents, "self", ["m", "gone-1"]), "Coordinator, 1 agent not shown in this workspace");
  assert.equal(parentSummary(agents, "self", ["gone-1", "gone-2"]), "2 agents not shown in this workspace");
  assert.deepEqual(hiddenParents(agents, "self", ["m", "gone-1", "self"]), ["gone-1"]);
});

test("a cycle refusal is told with the agent's name", () => {
  const name = (id: string) => agents.find(item => item.id === id)?.name;
  const cycle = Object.assign(new Error("Parent agent 'b' would create a relationship cycle"), { status_code: 409 });
  assert.equal(parentRefusal(cycle, name), "Adding Billing would create a loop of agents handing work to each other.");
  assert.equal(parentRefusal(Object.assign(new Error("Parent agent 'gone' would create a relationship cycle"), { status_code: 409 }), name), "That change would create a loop of agents handing work to each other.");
  assert.equal(parentRefusal(Object.assign(new Error("'parent_ids' must contain at least one parent agent ID"), { status_code: 422 }), name), "This agent needs at least one parent agent.");
  assert.equal(parentRefusal(Object.assign(new Error("Synthetic failure"), { status_code: 403 }), name), null);
  assert.equal(parentRefusal(new Error("Parent agent 'b' would create a relationship cycle"), name), null);
});

test("the parent assignment lists every other agent, with why one cannot be chosen, and never an ID", () => {
  const rows = parentResources(agents, "self", ["m", "gone-1"], { b: "Would create a loop with this agent" });
  assert.deepEqual(rows.map(row => row.label), ["Coordinator", "Billing", "System Helper", "Zed Specialist", "Agent not shown here"]);
  assert.equal(rows.some(row => row.id === "self"), false);
  assert.equal(rows.find(row => row.id === "m")?.description, "Main agent");
  assert.equal(rows.find(row => row.id === "sys")?.unavailableReason, "System agents can’t be chosen as parents here");
  assert.equal(rows.find(row => row.id === "b")?.unavailableReason, "Would create a loop with this agent");
  assert.equal(rows.find(row => row.id === "s")?.unavailableReason, undefined);
  assert.equal(rows.find(row => row.id === "gone-1")?.unavailableReason, "Not in this workspace");
  // Several unnamed parents are told apart by a number, not by their IDs.
  assert.deepEqual(parentResources(agents, "self", ["gone-1", "gone-2"]).slice(-2).map(row => row.label), ["Agent not shown here (1)", "Agent not shown here (2)"]);
});

test("a parent change is described by the one agent it adds or removes", () => {
  const name = (id: string) => agents.find(item => item.id === id)?.name;
  assert.equal(describeParentChange(["m"], ["m", "b"], name), "add Billing as a parent");
  assert.equal(describeParentChange(["m"], ["m", "b"], name, true), "Added Billing as a parent");
  assert.equal(describeParentChange(["m", "b"], ["m"], name, true), "Removed Billing as a parent");
  assert.equal(describeParentChange(["m", "gone"], ["m"], name), "remove an agent not shown here as a parent");
  assert.equal(describeParentChange(["m"], ["b", "s"], name), "change the parent agents");
});

test("Cancel's message names what was saved immediately, and is untouched when nothing was", () => {
  // No label: byte for byte what the host said, including nothing.
  assert.equal(cancelMessage("Changes discarded.", []), "Changes discarded.");
  assert.equal(cancelMessage(null, []), null);
  assert.equal(cancelMessage("Your earlier save was applied.", ["  "]), "Your earlier save was applied.");
  // Labels and no draft: nothing is said to be discarded.
  assert.equal(cancelMessage(null, ["Parent agents"]), "Parent agents were already saved.");
  // Labels and drafts.
  assert.equal(cancelMessage("Changes discarded.", ["Parent agents"]), "Draft changes discarded. Parent agents were already saved.");
  // Another host message keeps its own words.
  assert.equal(cancelMessage("Your earlier save was applied.", ["Parent agents"]), "Your earlier save was applied. Parent agents were already saved.");
  // Each label once, in the order first reported, joined as a list.
  assert.equal(cancelMessage(null, ["Parent agents", "Skill assignments", "Parent agents"]), "Parent agents and Skill assignments were already saved.");
  assert.equal(listLabels(["A", "B", "C"]), "A, B and C");assert.equal(listLabels([]), "");
});

test("a parent write whose confirming read fails is unconfirmed whatever the read's status, and keeps the cached config", async () => {
  for (const status of [404, 403, 503]) {
    const { api, repository } = await setup();await repository.detail(specialistId, signal());
    const cached = repository.cachedAgentConfig(specialistId);assert.ok(cached);
    api.failAfter({ write: `PUT /api/v1/agents/${billingId}/sub-agents/${specialistId}`, read: `GET ${subPath}`, status });
    const outcome = await outcomeOf(() => repository.saveParents(specialistId, [rootId, billingId]));
    assert.equal(outcome.status, "unconfirmed", `a ${status} on the read after an accepted write`);
    assert.deepEqual(savedParents(api.state, specialistId), [rootId, billingId], "the write is in place");
    // Config saves need the cached config: an unconfirmed parent write must not take it away.
    assert.deepEqual(repository.cachedAgentConfig(specialistId),cached);
    const detail = await repository.detail(specialistId, signal());
    await repository.saveConfig(specialistId, { ...detail.config, description: "Saved after the unconfirmed parent write" });
    assert.equal(api.configs[specialistId].description, "Saved after the unconfirmed parent write");
  }
});

test("parent changes keep the agent address stable and reconcile failed confirmations without replay", async () => {
  const {api,repository}=await setup(false,fixture=>{fixture.configs[specialistId].parent_ids=[rootId,billingId];});
  const edge=`DELETE /api/v1/agents/${rootId}/sub-agents/${specialistId}`;
  api.failAfter({write:edge,read:`GET ${subPath}`,status:503});
  assert.equal((await outcomeOf(()=>repository.saveParents(specialistId,[billingId]))).status,"unconfirmed");
  assert.deepEqual(savedParents(api.state,specialistId),[billingId]);
  const before=api.calls.length;
  assert.equal((await outcomeOf(()=>repository.saveParents(specialistId,[billingId]))).status,"rejected");
  assert.equal(api.calls.length,before);
  assert.deepEqual(await repository.readParents(specialistId,signal()),[billingId]);
  assert.ok((await repository.readChildAgents(billingId,signal())).includes("SDK Specialist"));
  assert.equal((await repository.readChildAgents(rootId,signal())).includes("SDK Specialist"),false);
  const form=await repository.detail(specialistId,signal());
  await repository.saveConfig(specialistId,{...form.config,description:"Stable ID after moving parents"});
  assert.equal(patches(api).at(-1)?.path,subPath);
  api.failures.set(`PATCH ${subPath}`,404);const since=api.calls.length;
  assert.equal((await outcomeOf(()=>repository.saveConfig(specialistId,{...form.config,description:"Not saved"}))).status,"rejected");
  assert.equal(api.calls.slice(since).filter(call=>call.method==="PATCH").length,1);
  const missing=await outcomeOf(()=>repository.saveParents(specialistId,[billingId,"90000000-0000-4000-8000-0000000000ff"]));
  assert.equal(missing.status,"rejected");assert.deepEqual(savedParents(api.state,specialistId),[billingId]);
});

test("an older Core's request-validation refusal is decoded without reporting the change as saved", async () => {
  const api = sdkApiFixture();
  const fetcher: typeof fetch = (input, init) => init?.method === "DELETE" ? Promise.resolve(Response.json({ detail: [{ type: "value_error", loc: ["body", "parent_ids"], msg: "Value error, 'parent_ids' must contain at least one parent agent ID", input: [] }] }, { status: 422 })) : api.fetcher(input, init);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: fetcher });
  await repository.list(signal());
  const outcome = await outcomeOf(() => repository.saveParents(specialistId, []));
  assert.equal(outcome.status, "rejected");
  const error = (outcome as { error: { status_code: number; body: { detail: { msg: string }[] } } }).error;
  assert.equal(error.status_code, 422);assert.ok(Array.isArray(error.body.detail), "detail is a list, as pydantic sends it");
  // The SDK puts the whole body in the message when detail is a list, so the reason is read from the message alone.
  assert.equal((error as unknown as Error).message,"Validation error");
  assert.equal(parentRefusal(error, () => undefined), "This agent needs at least one parent agent.");
  assert.equal(parentRefusal(Object.assign(new Error("Parent agents not found: 90000000-0000-4000-8000-0000000000ff"), { status_code: 404 }), () => undefined), "A saved parent agent no longer exists. Remove it from the list first.");
  // When the agent that is gone is the one being added, that is what is said, by name when there is one.
  const gone = Object.assign(new Error("Parent agents not found: b"), { status_code: 404 });
  assert.equal(parentRefusal(gone, id => id === "b" ? "Billing" : undefined, ["b"]), "Billing no longer exists.");
  assert.equal(parentRefusal(gone, () => undefined, ["b"]), "That agent no longer exists.");
  assert.equal(parentRefusal(gone, () => "Billing", ["other"]), "A saved parent agent no longer exists. Remove it from the list first.");
});

test("native parent refusal codes identify only the attempted missing parent",()=>{
 const error=Object.assign(new Error("Agent not found"),{status_code:404,code:"agent_not_found",body:{code:"agent_not_found",details:{agent_id:"gone"}}});
 assert.equal(parentRefusal(error,id=>id==="gone"?"Billing Specialist":undefined,["gone"]),"Billing Specialist no longer exists.");
 assert.equal(parentRefusal(error,()=>undefined,["another"]),null);
});
