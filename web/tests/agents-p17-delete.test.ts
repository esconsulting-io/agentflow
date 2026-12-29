import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { DeleteRefusedError, DeleteStillListedError, DeleteTimedOutError, consequenceLines, createBusyHold, deleteRefusal } from "../src/lib/agents/delete.ts";
import p17, { unsettledDeleteReason } from "../src/lib/agents/scenes/p17.ts";
import { checkSave } from "../src/lib/agents/scenes/registry.ts";
import { WriteUnconfirmedError, outcomeOf } from "../src/lib/agents/write-outcome.ts";
import { authorizedPath, rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { agentExists, denyDelete, listSpecialistAsCore } from "./fixtures/sdk/delete.ts";
import { savedParents, seedOwnership, seedSpecialist } from "./fixtures/sdk/relationships.ts";

// P17 repository operations against the synthetic wire fixture and the installed SDK.
const billingId = "90000000-0000-4000-8000-000000000021", systemId = "90000000-0000-4000-8000-000000000023", looseId = "90000000-0000-4000-8000-000000000024";
const subPath = `/api/v1/agents/${specialistId}`;
const signal = () => new AbortController().signal;
type Api = ReturnType<typeof sdkApiFixture>;
async function setup(prepare?: (api: Api) => void, scoped = false) {
  const api = sdkApiFixture();
  prepare?.(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: scoped ? authorizedPath : null, fetch: api.fetcher });
  await repository.list(signal());
  return { api, repository };
}
const deletes = (api: Api) => api.calls.filter(call => call.method === "DELETE").map(call => call.path);
const status = (outcome: { status: string }) => outcome.status;

test("deleteAgent sends one DELETE at the specialist's address and confirms it by reading the lists", async () => {
  const { api, repository } = await setup(fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [rootId, specialistId] }));
  // Cache the child's config, which names the specialist as a parent.
  await repository.detail(billingId, signal());
  assert.deepEqual((repository.cachedAgentConfig(billingId) as { parent_ids: string[] }).parent_ids, [rootId, specialistId]);
  const before = api.calls.length;
  assert.equal(await repository.deleteAgent(specialistId), "deleted");
  assert.deepEqual(deletes(api), [subPath]);
  const after = api.calls.slice(before).map(call => `${call.method} ${call.path}`);
  assert.equal(after[0], `DELETE ${subPath}`);
  assert.ok(after.indexOf("GET /api/v1/agents") > 0 && after.includes(`GET /api/v1/agents/${rootId}/sub-agents`), "the lists are read after the delete");
  assert.equal(agentExists(api.state, specialistId), false);
  // Relationships went with it; the child is kept, and its stale cached config is dropped.
  assert.deepEqual(savedParents(api.state, billingId), [rootId]);
  assert.equal(repository.cachedAgentConfig(billingId), null);
  // The repository no longer knows the agent: nothing more can be sent for it.
  const again = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(again), "rejected");assert.deepEqual(deletes(api), [subPath]);
  assert.equal(await repository.agentDeleted(specialistId), true);
  assert.deepEqual((await repository.list(signal())).agents.map(agent => agent.name), ["SDK Coordinator", "Billing Specialist"]);
});

test("a scoped delete confirms the catalog without reading or writing scope bindings", async () => {
  const { api, repository } = await setup(fixture => seedOwnership(fixture.state, specialistId, authorizedPath.scope), true);
  const before = api.calls.length;
  assert.equal(await repository.deleteAgent(specialistId), "deleted");
  assert.deepEqual(deletes(api), [subPath]);
  assert.ok(!api.calls.slice(before).some(call => call.path.startsWith("/api/v1/admin/scopes/")));
  assert.equal(api.state.effective.resource_bindings.length, 0);
});

test("deleteAgent refuses the main agent, a system agent and a read-only agent before anything is sent", async () => {
  const { api, repository } = await setup(fixture => seedSpecialist(fixture.state, { id: systemId, name: "System Helper", system: true }));
  for (const [id, reason] of [[rootId, /main agent/], [systemId, /System agents/], ["missing", /no longer in this workspace/]] as const) {
    const outcome = await outcomeOf(() => repository.deleteAgent(id));
    assert.equal(status(outcome), "rejected");
    assert.ok(outcome.status === "rejected" && outcome.error instanceof DeleteRefusedError);
    assert.match(deleteRefusal((outcome as { error: unknown }).error), reason);
  }
  // Created at the tenant and opened at a product: not this scope's to delete.
  const scoped = await setup(undefined, true);
  const outcome = await outcomeOf(() => scoped.repository.deleteAgent(specialistId));
  assert.equal(status(outcome), "rejected");assert.match(deleteRefusal((outcome as { error: unknown }).error), /scope that created it/);
  assert.deepEqual([...deletes(api), ...deletes(scoped.api)], []);
});

test("a refusal by Core is rejected with nothing deleted, and its reason carries no Core text", async () => {
  const { api, repository } = await setup(fixture => denyDelete(fixture.state, specialistId));
  const outcome = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(outcome), "rejected");assert.equal((outcome as { error: { cause: { status_code: number } } }).error.cause.status_code, 403);
  assert.equal(deleteRefusal((outcome as { error: unknown }).error), "Only its creator or a tenant admin can delete it.");
  assert.equal(agentExists(api.state, specialistId), true);assert.deepEqual(deletes(api), [subPath]);
  // The agent is still known, so it can be deleted once Core allows it.
  api.failNth(`DELETE ${subPath}`, 1, 409);
  const conflict = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(conflict), "rejected");assert.equal(deleteRefusal((conflict as { error: unknown }).error), "AgentFlow refused the request.");
});

test("a delete with no definite answer is unconfirmed, and agentDeleted reads what happened without writing", async () => {
  const { api, repository } = await setup();
  api.failNth(`DELETE ${subPath}`, 1, 503);
  const outcome = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(outcome), "unconfirmed");
  assert.equal(await repository.agentDeleted(specialistId, signal()), false);
  assert.deepEqual(deletes(api), [subPath]);
  // Accepted, and the confirming read fails: unconfirmed, not failed; the read then finds it gone.
  api.failAfter({ write: `DELETE ${subPath}`, read: "GET /api/v1/agents" });
  const accepted = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(accepted), "unconfirmed");assert.ok((accepted as { error: unknown }).error instanceof WriteUnconfirmedError);
  assert.equal(agentExists(api.state, specialistId), false);
  assert.equal(await repository.agentDeleted(specialistId, signal()), true);
  assert.deepEqual(deletes(api), [subPath, subPath]);
});

test("a delete Core accepts while the lists still show the agent is unconfirmed as still listed", async () => {
  const { api, repository } = await setup();
  api.setWritesEnabled(false);
  const outcome = await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(status(outcome), "unconfirmed");assert.ok((outcome as { error: unknown }).error instanceof DeleteStillListedError);
  assert.equal(await repository.agentDeleted(specialistId), false);
  assert.deepEqual(deletes(api), [subPath]);
});

test("a 404 for an agent the lists no longer show is already-gone; one the lists still show is a refusal", async () => {
  const { api, repository } = await setup(fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", listed: true }));
  // Deleted elsewhere after this repository read the catalog.
  await api.fetcher(`https://sdk.example.invalid${subPath}`, { method: "DELETE" });
  assert.equal(await repository.deleteAgent(specialistId), "already-gone");
  assert.equal(deletes(api).filter(path => path === subPath).length, 2);
  // Addressed under an agent that is no longer its parent: Core answers 404 and deletes nothing.
  const moved = await setup(fixture => {
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", listed: true });
  });
  (moved.api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [billingId];moved.api.state.parents.set(specialistId, billingId);
  assert.equal(await moved.repository.deleteAgent(specialistId),"deleted");
  assert.equal(agentExists(moved.api.state,specialistId),false);
  assert.deepEqual(deletes(moved.api),[subPath]);
});

test("a root agent that is not the main agent is deleted with agents.delete", async () => {
  const { api, repository } = await setup(fixture => { fixture.roots.push({ id: looseId, name: "loose-agent", display_name: "Loose Agent", description: "", metadata: {}, is_system: false });fixture.configs[looseId] = { ...fixture.configs[rootId], name: "loose-agent" }; });
  assert.equal(await repository.deleteAgent(looseId), "deleted");
  assert.deepEqual(deletes(api), [`/api/v1/agents/${looseId}`]);
  assert.equal(agentExists(api.state, looseId), false);
});

test("a delete that does not answer within the limit is unconfirmed, and its late answer changes nothing more", async () => {
  const { api, repository } = await setup();
  const held = api.hold(`DELETE ${subPath}`);
  const outcome = await outcomeOf(() => repository.deleteAgent(specialistId, { timeoutMs: 20 }));
  assert.equal(status(outcome), "unconfirmed");assert.ok((outcome as { error: unknown }).error instanceof DeleteTimedOutError);
  held.release();await new Promise(resolve => setTimeout(resolve, 20));
  // Nothing was sent again; the read finds what the late answer did.
  assert.deepEqual(deletes(api), [subPath]);
  assert.equal(await repository.agentDeleted(specialistId, signal()), true);
  // The confirming read is bounded too.
  const second = await setup();
  const read = second.api.hold("GET /api/v1/agents");
  const slow = await outcomeOf(() => second.repository.deleteAgent(specialistId, { timeoutMs: 20 }));
  assert.equal(status(slow), "unconfirmed");read.release();
  assert.deepEqual(deletes(second.api), [subPath]);
});

test("the busy hold sets the flag once, gives it back once, and never clears a flag it does not hold", () => {
  let busy = false;const changes: boolean[] = [];
  const flag = { get: () => busy, set: (value: boolean) => { busy = value;changes.push(value); } };
  const hold = createBusyHold(flag);
  assert.equal(hold.take(), true);assert.equal(busy, true);assert.equal(hold.held, true);
  assert.equal(hold.take(), false, "not taken twice");
  hold.release();hold.release();
  assert.equal(busy, false);assert.deepEqual(changes, [true, false]);
  // Something else is busy (a save): the hold is refused, and a release then leaves that flag alone.
  busy = true;
  assert.equal(hold.take(), false);hold.release();assert.equal(busy, true);
  // Given back, and then released once more after a later owner set the flag: that owner's flag stays.
  busy = false;assert.equal(hold.take(), true);hold.release();busy = true;hold.release();assert.equal(busy, true);
});

test("a refusal is worded for the address the delete used", async () => {
  // By its own ID Core requires a tenant admin; being the creator is not enough there.
  const { api, repository } = await setup(fixture => { fixture.roots.push({ id: looseId, name: "loose-agent", display_name: "Loose Agent", description: "", metadata: {}, is_system: false });fixture.configs[looseId] = { ...fixture.configs[rootId], name: "loose-agent" };denyDelete(fixture.state, looseId); });
  const outcome = await outcomeOf(() => repository.deleteAgent(looseId));
  assert.equal(status(outcome), "rejected");
  assert.equal(deleteRefusal((outcome as { error: unknown }).error), "Only its creator or a tenant admin can delete it.");
  assert.equal(agentExists(api.state, looseId), true);
  assert.equal(deleteRefusal({ status_code: 403 }), "Only its creator or a tenant admin can delete it.");
  assert.equal(deleteRefusal({ status_code: 403 }, "root"), "Only a tenant admin can delete it.");
  assert.equal(deleteRefusal({ status_code: 404 }, "root"), "AgentFlow couldn’t find it. Try again.");
  // A refusal settles the delete: nothing is unsettled.
  assert.equal(repository.deleteUnsettled(looseId), false);
});

test("a delete is unsettled from an unknown outcome until a read settles it", async () => {
  const { api, repository } = await setup();
  assert.equal(repository.deleteUnsettled(specialistId), false);
  api.failNth(`DELETE ${subPath}`, 1, 503);
  await outcomeOf(() => repository.deleteAgent(specialistId));
  assert.equal(repository.deleteUnsettled(specialistId), true);
  // A read that fails settles nothing.
  api.failNth("GET /api/v1/agents", 1, 500);
  await assert.rejects(repository.agentDeleted(specialistId, signal()));
  assert.equal(repository.deleteUnsettled(specialistId), true);
  // The request answered and the agent is still listed: it was not deleted.
  assert.equal(await repository.agentDeleted(specialistId, signal()), false);
  assert.equal(repository.deleteUnsettled(specialistId), false);
});

test("while a timed-out request is unanswered, a read that still lists the agent does not settle it", async () => {
  const { api, repository } = await setup();
  const held = api.hold(`DELETE ${subPath}`, { when: "before" });
  const outcome = await outcomeOf(() => repository.deleteAgent(specialistId, { timeoutMs: 20 }));
  const error = (outcome as { error: unknown }).error;
  assert.ok(error instanceof DeleteTimedOutError);
  let answered = false;void error.answered.then(() => { answered = true; });
  assert.equal(await repository.agentDeleted(specialistId, signal()), false);
  assert.equal(repository.deleteUnsettled(specialistId), true, "still listed, but the request may yet delete it");
  assert.equal(answered, false);
  // A read that began before the answer and ends after it shows the old lists: it settles nothing either.
  const read = api.hold(`GET /api/v1/agents/${rootId}/sub-agents`);
  const stale = repository.agentDeleted(specialistId, signal());
  await read.held;
  // The late answer arrives: `answered` settles.
  held.release();await error.answered;
  read.release();
  assert.equal(await stale, false);
  assert.equal(repository.deleteUnsettled(specialistId), true, "a read begun before the answer does not say it was not deleted");
  // A read made now finds the agent gone.
  assert.equal(answered, true);
  assert.equal(await repository.agentDeleted(specialistId, signal()), true);
  assert.equal(repository.deleteUnsettled(specialistId), false);
  assert.deepEqual(deletes(api), [subPath]);
});

test("after a parent is deleted, a child it was addressed under is addressed where the lists show it", async () => {
  // Billing Specialist's only parent is the specialist, and it is listed under it.
  const { api, repository } = await setup(fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  assert.deepEqual(await repository.deleteConsequences(specialistId, signal()), { children: ["Billing Specialist"], orphaned: ["Billing Specialist"] });
  assert.equal(await repository.deleteAgent(specialistId), "deleted");
  // Core keeps the child with no parent. Admin discovery addresses it under a surviving agent.
  assert.equal(agentExists(api.state, billingId), true);assert.deepEqual(savedParents(api.state, billingId), []);
  const before = api.calls.length;
  const detail = await repository.detail(billingId, signal());
  assert.equal(detail.config.name, "Billing Specialist");
  const paths = api.calls.slice(before).map(call => call.path);
  assert.ok(paths.length > 0 && paths.every(path => !path.includes(specialistId)), `no request under the deleted agent: ${paths.join(", ")}`);
  assert.ok(paths.includes(`/api/v1/agents/${billingId}`));
  // A catalog read addresses it the same way.
  await repository.list(signal());
  assert.equal((await repository.detail(billingId, signal())).config.name, "Billing Specialist");

  // With another parent left, it is addressed under that one.
  const two = await setup(fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId, rootId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  assert.deepEqual(await two.repository.deleteConsequences(specialistId, signal()), { children: ["Billing Specialist"], orphaned: [] });
  assert.equal(await two.repository.deleteAgent(specialistId), "deleted");
  const start = two.api.calls.length;
  await two.repository.detail(billingId, signal());
  assert.ok(two.api.calls.slice(start).some(call => call.path === `/api/v1/agents/${billingId}`));
});

test("deleteConsequences says it could not tell when a child's saved parents cannot be read, and sends no write", async () => {
  const { api, repository } = await setup(fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  api.failNth(`GET /api/v1/agents/${billingId}`, 1, 500);
  assert.deepEqual(await repository.deleteConsequences(specialistId, signal()), { children: ["Billing Specialist"], orphaned: null });
  assert.deepEqual(await repository.deleteConsequences(rootId, signal()), { children: ["SDK Specialist"], orphaned: ["SDK Specialist"] });
  assert.deepEqual(api.calls.filter(call => ["DELETE", "PATCH", "PUT"].includes(call.method)), []);
});

test("a Save with Config changes is refused while the agent's delete is unsettled, and only then", async () => {
  const { api, repository } = await setup();
  const input = { agentId: specialistId, drafts: {}, baselines: {}, repository, dirtySlices: ["config.base"] };
  assert.equal(await checkSave([p17], input as never, ["config"]), null);
  api.failNth(`DELETE ${subPath}`, 1, 503);
  await outcomeOf(() => repository.deleteAgent(specialistId));
  const refusal = await checkSave([p17], input as never, ["config"]);
  assert.equal(refusal?.reason, unsettledDeleteReason);assert.equal(refusal?.scene, "P17");
  // Another agent is not held, and the check adds no field to the Config save.
  assert.equal(await checkSave([p17], { ...input, agentId: rootId } as never, ["config"]), null);
  assert.deepEqual(await (p17.save![0] as { fields(input: unknown): unknown }).fields(input), {});
  // Once a read settles it, Save is allowed again.
  assert.equal(await repository.agentDeleted(specialistId, signal()), false);
  assert.equal(await checkSave([p17], input as never, ["config"]), null);
});

test("the confirmation's statements about child agents: singular, plural, mixed, unknown, and a list from four", () => {
  assert.deepEqual(consequenceLines({ children: [], orphaned: [] }), []);
  assert.deepEqual(consequenceLines({ children: ["A"], orphaned: ["A"] }), [{ text: "A will be left with no parent agent, so no agent will hand work to it." }]);
  assert.deepEqual(consequenceLines({ children: ["A", "B"], orphaned: ["A", "B"] }), [{ text: "A and B will be left with no parent agent, so no agent will hand work to them." }]);
  assert.deepEqual(consequenceLines({ children: ["A", "B", "C"], orphaned: ["B"] }), [
    { text: "B will be left with no parent agent, so no agent will hand work to it." },
    { text: "A and C will no longer have it as a parent agent." },
  ]);
  assert.deepEqual(consequenceLines({ children: ["A"], orphaned: null }), [{ text: "A will no longer have it as a parent agent. If it has no other parent agent, it will be left with none." }]);
  assert.deepEqual(consequenceLines({ children: ["A", "B"], orphaned: null }), [{ text: "A and B will no longer have it as a parent agent. Any of them with no other parent agent will be left with none." }]);
  // Four or more: names are a list under each statement, and a group of one is still worded for one.
  assert.deepEqual(consequenceLines({ children: ["A", "B", "C", "D"], orphaned: ["A"] }), [
    { text: "This agent will be left with no parent agent, so no agent will hand work to it:", names: ["A"] },
    { text: "These agents will no longer have it as a parent agent:", names: ["B", "C", "D"] },
  ]);
  assert.deepEqual(consequenceLines({ children: ["A", "B", "C", "D"], orphaned: null }), [{ text: "These agents will no longer have it as a parent agent. Any of them with no other parent agent will be left with none:", names: ["A", "B", "C", "D"] }]);
});
