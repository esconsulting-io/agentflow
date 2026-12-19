import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import * as deletes from "../src/lib/agents/delete.ts";
import { WriteRejectedError, outcomeOf } from "../src/lib/agents/write-outcome.ts";
import { authorizedPath, ref, rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { agentExists, listSpecialistAsCore } from "./fixtures/sdk/delete.ts";
import { savedParents, seedOwnership, seedSpecialist } from "./fixtures/sdk/relationships.ts";

// Fix C (resources, relationships, access and delete on the saved agent): repository rules against the
// synthetic wire fixture and the installed SDK. Each test fails without the fix it names.
const billingId = "90000000-0000-4000-8000-000000000021", otherId = "90000000-0000-4000-8000-000000000022";
const subPath = `/api/v1/agents/${specialistId}`;
const signal = () => new AbortController().signal;
// Read through the namespace so that, without the fix, each test fails on its own assertion and not on a missing export.
const { DeleteUnsettledError, unsettledDeleteReason } = deletes as unknown as { DeleteUnsettledError: new () => Error; unsettledDeleteReason: string };
type Api = ReturnType<typeof sdkApiFixture>;
async function setup(prepare?: (api: Api) => void, scoped = false) {
  const api = sdkApiFixture();
  prepare?.(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: scoped ? authorizedPath : null, fetch: api.fetcher });
  await repository.list(signal());
  return { api, repository };
}
const writesOf = (api: Api, from = 0) => api.calls.slice(from).filter(call => !["GET", "HEAD"].includes(call.method) && !/effective-config/.test(call.path)).map(call => `${call.method} ${call.path}`);
/** Deleting Billing Specialist's only parent leaves it discoverable through Core's admin fallback. */
async function orphaned(prepare?: (api: Api) => void) {
  const made = await setup(fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
    seedSpecialist(fixture.state, { id: otherId, name: "Other Specialist" });
    prepare?.(fixture);
  });
  assert.equal(await made.repository.deleteAgent(specialistId), "deleted");
  assert.deepEqual(savedParents(made.api.state, billingId), []);
  assert.deepEqual(await made.repository.readParents(billingId, signal()), []);
  return made;
}

// ---- Item 7: an agent with no parent can be given one ------------------------------------------------

test("an agent with no parent is given one at that parent's address, and is addressed under it from then on", async () => {
  const { api, repository } = await orphaned();
  const before = api.calls.length;
  assert.deepEqual(await repository.saveParents(billingId, [rootId]), [rootId]);
  // SDK 2.2.23 `agents.subagents.update(parent, id, { parent_ids })`: one PATCH under the new parent, with only the set.
  const sent = api.calls.slice(before).filter(call => call.method === "PUT");
  assert.deepEqual(sent.map(call => call.path), [`/api/v1/agents/${rootId}/sub-agents/${billingId}`]);
  assert.deepEqual(sent[0].body, {});
  assert.deepEqual(savedParents(api.state, billingId), [rootId]);
  // Confirmed by a read under that parent, which is where every later request goes.
  const paths = api.calls.slice(before).map(call => `${call.method} ${call.path}`);
  assert.ok(paths.includes(`GET /api/v1/agents/${billingId}`));
  const later = api.calls.length;
  assert.equal((await repository.detail(billingId, signal())).config.name, "Billing Specialist");
  assert.ok(api.calls.slice(later).every(call => call.path.startsWith(`/api/v1/agents/${billingId}`)), api.calls.slice(later).map(call => call.path).join(", "));
  assert.deepEqual(await repository.readParents(billingId, signal()), [rootId]);
  assert.ok((await repository.readChildAgents(rootId, signal())).includes("Billing Specialist"));
  // A second parent is then an ordinary change of the set, at the specialist's address.
  assert.deepEqual((await repository.saveParents(billingId, [rootId, otherId])).sort(), [rootId, otherId].sort());
  // A fresh catalog read addresses it the same way.
  await repository.list(signal());
  assert.deepEqual((await repository.readParents(billingId, signal())).sort(), [rootId, otherId].sort());
});

test("a refused first parent leaves the agent as it was, and the main agent never takes a parent", async () => {
  const { api, repository } = await orphaned();
  api.failNth(`PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`, 1, 403);
  const refused = await outcomeOf(() => repository.saveParents(billingId, [rootId]));
  assert.equal(refused.status, "rejected");
  assert.deepEqual(savedParents(api.state, billingId), []);
  // Still read through the admin fallback, with no parent.
  const before = api.calls.length;
  assert.deepEqual(await repository.readParents(billingId, signal()), []);
  assert.deepEqual(api.calls.slice(before).filter(call=>!/(tools|skills|artifact-types|knowledge-bases|guardrails)$/.test(call.path)).map(call => call.path), [`/api/v1/agents/${billingId}`]);
  // Saving an empty set remains valid; the main agent is refused before anything is sent.
  const writes = writesOf(api).length;
  assert.deepEqual(await repository.saveParents(billingId, []), []);
  const main = await outcomeOf(() => repository.saveParents(rootId, [otherId]));
  assert.ok(main.status === "rejected" && main.error instanceof WriteRejectedError);
  assert.equal(writesOf(api).length, writes);
});

test("a first parent whose confirming read fails is unconfirmed, and the next read finds where the agent is now", async () => {
  const { api, repository } = await orphaned();
  api.failAfter({ write: `PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`, read: `GET /api/v1/agents/${billingId}`, status: 503 });
  const outcome = await outcomeOf(() => repository.saveParents(billingId, [rootId]));
  assert.equal(outcome.status, "unconfirmed");
  assert.deepEqual(savedParents(api.state, billingId), [rootId]);
  // The read looks under the parent the write would have attached it to, and adopts that address.
  assert.deepEqual(await repository.readParents(billingId, signal()), [rootId]);
  const later = api.calls.length;
  await repository.detail(billingId, signal());
  assert.ok(api.calls.slice(later).every(call => call.path.startsWith(`/api/v1/agents/${billingId}`)));

  // Sent, never applied: the read under the parent answers 404, and the agent is still read by its own ID, with no parent.
  const second = await orphaned();
  second.api.failNth(`PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`, 1, 503);
  assert.equal((await outcomeOf(() => second.repository.saveParents(billingId, [rootId]))).status, "unconfirmed");
  assert.deepEqual(await second.repository.readParents(billingId, signal()), []);
  assert.equal((await second.repository.detail(billingId, signal())).config.name, "Billing Specialist");
});

// ---- Item 13: every writer is held while a delete is unsettled ----------------------------------------

test("while a delete is unsettled every write to that agent is refused before anything is sent, with one reason", async () => {
  // Created at the product, so it can be deleted and its availability written there.
  const { api, repository } = await setup(fixture => seedOwnership(fixture.state, specialistId, ref), true);
  const tenant = await setup();
  for (const made of [tenant]) {
    made.api.failNth(`DELETE ${subPath}`, 1, 503);
    assert.equal((await outcomeOf(() => made.repository.deleteAgent(specialistId))).status, "unconfirmed");
    assert.equal(agentExists(made.api.state, specialistId), true);
    const from = made.api.calls.length;
    const writers: [string, () => Promise<unknown>][] = [
      ["saveInstructions", () => made.repository.saveInstructions(specialistId, "New text")],
      ["checkInstructions", () => made.repository.checkInstructions(specialistId, signal())],
      ["updateAgentFields", () => made.repository.updateAgentFields(specialistId, { description: "Changed" })],
      ["changeResources", () => made.repository.changeResources(specialistId, "tools", { add: ["90000000-0000-4000-8000-000000000010"] })],
      ["saveResources", () => made.repository.saveResources(specialistId, "skills", [])],
      ["saveParents", () => made.repository.saveParents(specialistId, [rootId])],
      ["savePromptComposition", () => made.repository.savePromptComposition(specialistId, {} as never)],
      ["checkPromptComposition", () => made.repository.checkPromptComposition(specialistId, {} as never, signal())],
      ["setToolApproval", () => made.repository.setToolApproval(specialistId, "90000000-0000-4000-8000-000000000011", true)],
    ];
    for (const [name, write] of writers) {
      const outcome = await outcomeOf(write);
      assert.equal(outcome.status, "rejected", name);
      assert.ok(outcome.status === "rejected" && typeof DeleteUnsettledError === "function" && outcome.error instanceof DeleteUnsettledError, name);
      assert.equal((outcome as { error: Error }).error.message, unsettledDeleteReason, name);
    }
    assert.deepEqual(made.api.calls.slice(from), [], "nothing was requested, read or write");
    // Reads are not held, and another agent is not held.
    assert.equal((await made.repository.detail(specialistId, signal())).config.name, "SDK Specialist");
    // A read that settles the delete releases every writer.
    assert.equal(await made.repository.agentDeleted(specialistId, signal()), false);
    assert.equal((await outcomeOf(() => made.repository.updateAgentFields(specialistId, { description: "Changed" }))).status, "confirmed");
  }
  // Scoped availability (the list's switch) is a write to the agent too.
  api.failNth(`DELETE ${subPath}`, 1, 503);
  await outcomeOf(() => repository.deleteAgent(specialistId));
  const from = api.calls.length;
  const availability = await outcomeOf(() => repository.setAvailability(specialistId, true));
  assert.ok(availability.status === "rejected" && typeof DeleteUnsettledError === "function" && availability.error instanceof DeleteUnsettledError);
  assert.deepEqual(api.calls.slice(from), []);
});

// ---- Item 12: a delete Core answered as done is known, even when no list read succeeds ------------------

test("a delete Core answered as done is remembered as accepted until a read of the lists, and only then", async () => {
  const { api, repository } = await setup();
  assert.equal(typeof repository.deleteAccepted, "function");assert.equal(repository.deleteAccepted(specialistId), false);
  // No definite answer: nothing is known.
  api.failNth(`DELETE ${subPath}`, 1, 503);
  assert.equal((await outcomeOf(() => repository.deleteAgent(specialistId))).status, "unconfirmed");
  assert.equal(repository.deleteAccepted(specialistId), false);
  assert.equal(await repository.agentDeleted(specialistId, signal()), false);
  // Answered 204, and the lists cannot be read: unconfirmed as before, and known to be accepted.
  api.failAfter({ write: `DELETE ${subPath}`, read: "GET /api/v1/agents", times: 2 });
  assert.equal((await outcomeOf(() => repository.deleteAgent(specialistId))).status, "unconfirmed");
  assert.equal(repository.deleteAccepted(specialistId), true);assert.equal(repository.deleteUnsettled(specialistId), true);
  // A read that fails changes nothing; one that succeeds settles it.
  await assert.rejects(() => repository.agentDeleted(specialistId, signal()));
  assert.equal(repository.deleteAccepted(specialistId), true);
  assert.equal(await repository.agentDeleted(specialistId, signal()), true);
  assert.equal(repository.deleteAccepted(specialistId), false);assert.equal(repository.deleteUnsettled(specialistId), false);

  // Answered 204 while the lists still show the agent: the read is the newer fact, so it is not "accepted".
  const listed = await setup();
  listed.api.setWritesEnabled(false);
  assert.equal((await outcomeOf(() => listed.repository.deleteAgent(specialistId))).status, "unconfirmed");
  assert.equal(listed.repository.deleteAccepted(specialistId), false);
});

// ---- PR #31 F4: a second top-level heading in a skill's instructions ---------------------------------

test("instructions move up one level only when the removed title was their only top-level heading", async () => {
  const { instructionsLift } = await import("../src/lib/skills-preview.ts");
  // The title is removed and only sub-headings are left: they follow the Panel's title, one level up.
  assert.equal(instructionsLift("# Research brief\n\n## Steps\n\nBody", "Research brief"), 1);
  // Nothing was removed: nothing moves.
  assert.equal(instructionsLift("# Steps\n\nBody", "Research brief"), 0);
  // A second top-level heading is left: it must not render at the Panel title's level.
  assert.equal(instructionsLift("# Research brief\n\nIntro\n\n# Appendix\n\n## Notes", "Research brief"), 0);
  // A "#" line inside fenced code is not a heading.
  assert.equal(instructionsLift("# Research brief\n\n```sh\n# comment\n```\n\n## Steps", "Research brief"), 1);
});

// ---- Row config.agents.resources.tool-main-partial: nothing is read after a main-agent tool change stops part-way ----

test("a main-agent tool change that fails after an accepted write is a partial change, and reads nothing", async () => {
  const resources = await import("../src/lib/agents/resources.ts") as unknown as { PartialToolChangeError?: new () => Error };
  const first = "90000000-0000-4000-8000-000000000010", second = "90000000-0000-4000-8000-000000000011";
  const { api, repository } = await setup();
  const patch = `DELETE /api/v1/agents/${rootId}/tools/${second}`;
  api.failNth(patch, 1, 503);
  const before = api.calls.length;
  const outcome = await outcomeOf(() => repository.changeResources(rootId, "tools", { add: [first], remove: [second] }));
  assert.equal(outcome.status, "unconfirmed");
  assert.equal(typeof resources.PartialToolChangeError, "function");
  assert.ok(outcome.status === "unconfirmed" && outcome.error instanceof resources.PartialToolChangeError!);
  // The caller keeps what it showed: no saved state is handed over, because none was read.
  assert.equal((outcome as { observed?: unknown }).observed, undefined);
  const sent = api.calls.slice(before).map(call => `${call.method} ${call.path}`);
  assert.deepEqual(sent.slice(sent.lastIndexOf(patch) + 1), [], "no request after the write that failed");
  assert.deepEqual((api.state.configs[rootId] as unknown as { tool_ids: string[] }).tool_ids, [second, first], "the first write stands");
  // The first write failing with no definite answer is unknown, not partial; a definite refusal of the first is a rejection.
  const fresh = await setup();
  fresh.api.failNth(`PUT /api/v1/agents/${rootId}/tools/${first}`, 1, 503);
  const unknown = await outcomeOf(() => fresh.repository.changeResources(rootId, "tools", { add: [first] }));
  assert.ok(unknown.status === "unconfirmed" && !(unknown.error instanceof resources.PartialToolChangeError!));assert.equal((unknown as { observed?: unknown }).observed, undefined);
  fresh.api.failNth(`PUT /api/v1/agents/${rootId}/tools/${first}`, 1, 409);
  assert.equal((await outcomeOf(() => fresh.repository.changeResources(rootId, "tools", { add: [first] }))).status, "rejected");
});


// ---- PR #45 review round 1 ----------------------------------------------------------------------------

test("F2: a first parent Core applied but never answered is found by the next read, and is never sent twice", async () => {
  const { api, repository } = await orphaned();
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`;
  // Core applies the write and its answer is lost: the state changes as the fixture's own handler changes it, and the request answers 503.
  api.setBeforeRequest(async call => {
    if (`${call.method} ${call.path}` !== attach) return;
    const { icon_color: _color, additional_context: _context, mention_type_keys: _mentions, ...rest } = api.state.configs[billingId] as Record<string, unknown>;
    api.state.configs[billingId] = { ...rest, require_approval: false, parent_ids: [rootId] } as never;api.state.parents.set(billingId, rootId);
  });
  api.failNth(attach, 1, 503);
  assert.equal((await outcomeOf(() => repository.saveParents(billingId, [rootId]))).status, "unconfirmed");
  api.setBeforeRequest(null);
  // Before the read settles it, the same change is refused without a request.
  const before = api.calls.length;
  const again = await outcomeOf(() => repository.saveParents(billingId, [rootId]));
  assert.equal(again.status, "rejected");assert.deepEqual(api.calls.slice(before), []);
  // The agent's own address answers without its parents (as Core's does), so only the read under the parent can tell.
  const own = await api.fetcher(`https://sdk.example.invalid/api/v1/agents/${billingId}`, {});
  assert.equal(own.status, 200);assert.deepEqual((await own.json()).agents.map((parent:{id:string})=>parent.id),[rootId]);
  assert.deepEqual(await repository.readParents(billingId, signal()), [rootId]);
  assert.deepEqual(writesOf(api).filter(write => write === attach), [attach]);
  // Settled: the agent is addressed under its parent, and a further change is an ordinary one.
  const later = api.calls.length;
  await repository.detail(billingId, signal());
  assert.ok(api.calls.slice(later).every(call => call.path.startsWith(`/api/v1/agents/${billingId}`)));
  assert.deepEqual((await repository.saveParents(billingId, [rootId, otherId])).sort(), [rootId, otherId].sort());
});

test("F2: a first parent sent and not applied is read as not attached, and can then be sent again", async () => {
  const { api, repository } = await orphaned();
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`;
  api.failNth(attach, 1, 503);
  assert.equal((await outcomeOf(() => repository.saveParents(billingId, [rootId]))).status, "unconfirmed");
  const before = api.calls.length;
  assert.deepEqual(await repository.readParents(billingId, signal()), []);
  // The admin fallback returns the authoritative empty parent set without attaching the route agent.
  assert.deepEqual(api.calls.slice(before).filter(call=>!/(tools|skills|artifact-types|knowledge-bases|guardrails)$/.test(call.path)).map(call => call.path), [`/api/v1/agents/${billingId}`]);
  assert.deepEqual(await repository.saveParents(billingId, [rootId]), [rootId]);
  assert.deepEqual(writesOf(api).filter(write => write === attach), [attach, attach]);
});

test("a first parent answered 404 is a refusal with nothing left to settle", async () => {
  const { api, repository } = await orphaned();
  api.failNth(`PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`, 1, 404);
  assert.equal((await outcomeOf(() => repository.saveParents(billingId, [rootId]))).status, "rejected");
  // Nothing to look for elsewhere: the next read uses the same administration route.
  const before = api.calls.length;
  assert.deepEqual(await repository.readParents(billingId, signal()), []);
  assert.deepEqual(api.calls.slice(before).filter(call=>!/(tools|skills|artifact-types|knowledge-bases|guardrails)$/.test(call.path)).map(call => call.path), [`/api/v1/agents/${billingId}`]);
});

test("a first parent answered with another set than was sent is unconfirmed with that set, at the new address", async () => {
  const { api, repository } = await orphaned();
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${billingId}`;
  let attached = false;
  // Between the write and its confirming read someone else adds a second parent.
  api.setBeforeRequest(async call => {
    if (`${call.method} ${call.path}` === attach) { attached = true;return; }
    if (attached && call.method === "GET" && call.path === `/api/v1/agents/${billingId}`) (api.state.configs[billingId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, otherId];
  });
  const outcome = await outcomeOf(() => repository.saveParents(billingId, [rootId]));
  api.setBeforeRequest(null);
  assert.equal(outcome.status, "unconfirmed");
  assert.deepEqual([...(outcome as { observed: string[] }).observed].sort(), [rootId, otherId].sort());
  // The read under the parent answered, so that is where the agent is addressed now.
  const later = api.calls.length;
  await repository.detail(billingId, signal());
  assert.ok(api.calls.slice(later).every(call => call.path.startsWith(`/api/v1/agents/${billingId}`)), api.calls.slice(later).map(call => call.path).join(", "));
});
