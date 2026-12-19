// P12: the resource assignment operations of the SDK repository, against the synthetic Core wire.
// These cover what the browser cannot reach directly: two changes started at the same moment
// (the shared queue and the per-tool guard), the guardrail assign-then-detach order, and how each
// failure is classified. Not connected verification.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { WriteRejectedError, WriteUnconfirmedError, classifyWriteError } from "../src/lib/agents/write-outcome.ts";
import { failedSections } from "../src/lib/agents/resources.ts";
import type { AssignedResource } from "../src/lib/agents/resources.ts";
import { rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { creationIds, seedCreationCatalogs, tenantGuardrail } from "./fixtures/sdk/create.ts";
import { knowledgeBasePaging, toolApprovals } from "./fixtures/sdk/resources.ts";

const first = "90000000-0000-4000-8000-000000000010", second = "90000000-0000-4000-8000-000000000011";
async function setup(prepare?: (api: ReturnType<typeof sdkApiFixture>) => void) {
  const api = sdkApiFixture();seedCreationCatalogs(api.state);prepare?.(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher });
  await repository.list(new AbortController().signal);
  return { api, repository };
}
const signal = () => new AbortController().signal;
const writes = (api: ReturnType<typeof sdkApiFixture>, since = 0) => api.calls.slice(since).filter(call => call.method !== "GET" && !call.path.includes("effective-config")).map(call => `${call.method} ${call.path}`);
const tool = (agent:string,id:string) => `/api/v1/agents/${agent}/tools/${id}`;
const rootPatch = `PUT ${tool(rootId,creationIds.findTimeTool)}`, subPatch = `PUT /api/v1/agents/${specialistId}/skills/${creationIds.alphaSkill}`;
const ids = (api: ReturnType<typeof sdkApiFixture>, agent: string) => api.configs[agent] as unknown as Record<string, string[]>;
const guardrail = (agent: string, id: string) => `/api/v1/agents/${agent}/guardrails/${id}`;

test("p12/ the read lists every assigned ID, names a missing record by type, and marks what cannot be added", async () => {
  const missing = "a1000000-0000-4000-8000-0000000000f1", another = "a1000000-0000-4000-8000-0000000000f2";
  const { repository } = await setup(api => {
    ids(api, specialistId).tool_ids = [second, missing, another];
    Object.assign(api.state.catalogs.tools.find(item => item.id === second)!, { source: "mcp_server", mcp_server_id: "issue-server" });
    api.state.catalogs.tools.push({ id: "a1000000-0000-4000-8000-0000000000e9", name: "Off", description: "", available: true, enabled: false }, { id: "a1000000-0000-4000-8000-0000000000e3", name: "Elsewhere", description: "", available: false });
  });
  const tools = (await repository.resources(specialistId, signal())).tools as AssignedResource[];
  assert.deepEqual(tools.filter(item => item.assigned).map(item => [item.name, item.status]), [["Same tool name", "available"]]);
  assert.equal(tools.some(item => item.name.includes(missing) || item.description.includes(missing)), false);
  assert.deepEqual(tools.filter(item => !item.available).map(item => item.status).sort(), ["unavailable", "unavailable"]);
  assert.equal(tools.find(item => item.name === "Find a time")?.group, "Calendar");
  assert.equal(tools.find(item => item.id === second)?.toolType, "MCP");
  assert.equal(tools.find(item => item.name === "Find a time")?.toolType, "Custom");
  assert.equal(tools.find(item => item.id === missing)?.toolType, undefined);
  // A specialist has no per-tool approval; the main agent's assigned tools carry it.
  assert.equal(tools.some(item => item.approval !== undefined), false);
});

test("p12/ the main agent's tools read carries each assigned tool's approval", async () => {
  const { repository } = await setup(api => { ids(api, rootId).tool_ids = [second, creationIds.findTimeTool];toolApprovals(api.state).set(`${rootId}:${creationIds.findTimeTool}`, true); });
  const tools = (await repository.resources(rootId, signal())).tools as AssignedResource[];
  assert.deepEqual(tools.filter(item => item.assigned).map(item => [item.id, item.approval]), [[second, false], [creationIds.findTimeTool, true]]);
  assert.equal(tools.find(item => item.id === first)?.approval, undefined);
});

test("p12/ two main-agent tool changes started together are written one after the other, each from the saved list", async () => {
  const { api, repository } = await setup();
  const hold = api.hold(rootPatch), since = api.calls.length;
  const add = repository.changeTools(rootId, { add: [creationIds.findTimeTool] }), remove = repository.changeTools(rootId, { remove: [second] });
  await hold.held;
  await new Promise(done => setTimeout(done, 30));
  assert.deepEqual(writes(api, since), [rootPatch], "the second change waits for the first");
  hold.release();
  await Promise.all([add, remove]);
  assert.deepEqual(writes(api,since),[rootPatch,`DELETE ${tool(rootId,second)}`]);
  assert.deepEqual(ids(api, rootId).tool_ids, [creationIds.findTimeTool]);
});

test("p12/ a second change to a tool whose change is pending is refused and sends nothing", async () => {
  const { api, repository } = await setup();
  const hold = api.hold(rootPatch), since = api.calls.length;
  const add = repository.changeTools(rootId, { add: [creationIds.findTimeTool] });
  await hold.held;
  await assert.rejects(repository.changeTools(rootId, { remove: [creationIds.findTimeTool] }), (error: unknown) => error instanceof WriteRejectedError && /already being changed/.test(error.message));
  hold.release();await add;
  assert.deepEqual(writes(api, since), [rootPatch]);
  // Once it has settled the tool can be changed again.
  await repository.changeTools(rootId, { remove: [creationIds.findTimeTool] });
  assert.deepEqual(ids(api, rootId).tool_ids, [second]);
});

test("p12/ a main-agent bulk change is one write per changed tool then one read; a specialist's is one write", async () => {
  const { api, repository } = await setup();
  let since = api.calls.length;
  const result = await repository.changeTools(rootId, { add: [creationIds.findTimeTool, creationIds.sendEmailTool, second], remove: [first] });
  assert.deepEqual(writes(api, since), [rootPatch, `PUT ${tool(rootId,creationIds.sendEmailTool)}`], "already assigned and already unassigned tools send nothing");
  assert.equal(api.calls.slice(since).filter(call => call.method === "GET" && call.path === `/api/v1/agents/${rootId}/tools`).length, 4, "assignment reads before and after writes");
  assert.deepEqual(result.tools.filter(item => item.assigned).map(item => item.id).sort(), [second, creationIds.findTimeTool, creationIds.sendEmailTool].sort());
  since = api.calls.length;
  await repository.changeTools(specialistId, { add: [creationIds.findTimeTool, creationIds.sendEmailTool], remove: [second] });
  assert.deepEqual(writes(api,since),[`PUT ${tool(specialistId,creationIds.findTimeTool)}`,`PUT ${tool(specialistId,creationIds.sendEmailTool)}`,`DELETE ${tool(specialistId,second)}`]);
  // Nothing to change: nothing is sent.
  since = api.calls.length;
  await repository.changeTools(specialistId, { add: [creationIds.findTimeTool], remove: [second] });
  assert.deepEqual(writes(api, since), []);
});

test("p12/ a main-agent tool change that fails first is a rejection; one that fails later is unconfirmed", async () => {
  const { api, repository } = await setup();
  api.failNth(rootPatch, 1, 422);
  const refused = await repository.changeTools(rootId, { add: [creationIds.findTimeTool, creationIds.sendEmailTool] }).catch(error => error);
  assert.equal(classifyWriteError(refused), "rejected");assert.deepEqual(ids(api, rootId).tool_ids, [second]);
  api.failNth(`PUT ${tool(rootId,creationIds.sendEmailTool)}`, 1, 422);
  const partial = await repository.changeTools(rootId, { add: [creationIds.findTimeTool, creationIds.sendEmailTool] }).catch(error => error);
  assert.ok(partial instanceof WriteUnconfirmedError, "an earlier write was accepted, so even a refusal leaves the change part saved");
  assert.deepEqual(ids(api, rootId).tool_ids, [second, creationIds.findTimeTool]);
  // A tool that cannot be added here is refused before anything is sent.
  const since = api.calls.length;
  await assert.rejects(repository.changeTools(rootId, { add: ["not-a-tool"] }), WriteRejectedError);
  assert.deepEqual(writes(api, since), []);
});

test("p12/ guardrails: every new ID is assigned, then every removed ID is detached, then the result is read", async () => {
  const { api, repository } = await setup(api => { api.state.catalogs.guardrails.push(tenantGuardrail("tone-check", "Tone check", "", false));ids(api, specialistId).guardrail_ids = [creationIds.piiGuardrail]; });
  const since = api.calls.length;
  const result = await repository.setGuardrails(specialistId, [creationIds.safetyGuardrail, "tone-check"]);
  assert.deepEqual(writes(api, since), [`PUT ${guardrail(specialistId, creationIds.safetyGuardrail)}`, `PUT ${guardrail(specialistId, "tone-check")}`, `DELETE ${guardrail(specialistId, creationIds.piiGuardrail)}`]);
  assert.deepEqual(result.guardrails.filter(item => item.assigned).map(item => item.id), [creationIds.safetyGuardrail, "tone-check"]);
  // The main agent is addressed by its own ID on the same route.
  const root = api.calls.length;
  await repository.setGuardrails(rootId, [creationIds.piiGuardrail]);
  assert.deepEqual(writes(api, root), [`PUT ${guardrail(rootId, creationIds.piiGuardrail)}`]);
});

test("p12/ guardrails: a failure after an accepted write is unconfirmed and carries what a reload read", async () => {
  const { api, repository } = await setup(api => { ids(api, specialistId).guardrail_ids = [creationIds.piiGuardrail]; });
  api.failNth(`DELETE ${guardrail(specialistId, creationIds.piiGuardrail)}`, 1, 422);
  const error = await repository.setGuardrails(specialistId, [creationIds.safetyGuardrail]).catch(value => value);
  assert.ok(error instanceof WriteUnconfirmedError);
  assert.deepEqual((error.observed as { guardrails: AssignedResource[] }).guardrails.filter(item => item.assigned).map(item => item.id), [creationIds.piiGuardrail, creationIds.safetyGuardrail]);
  // The first request refused: nothing was saved, and the SDK's own error passes through.
  api.failNth(`PUT ${guardrail(rootId, creationIds.piiGuardrail)}`, 1, 403);
  const refused = await repository.setGuardrails(rootId, [creationIds.piiGuardrail]).catch(value => value);
  assert.equal(classifyWriteError(refused), "rejected");assert.equal(refused instanceof WriteUnconfirmedError, false);
  assert.deepEqual(ids(api, rootId).guardrail_ids, []);
});

test("p12/ per-tool approval is confirmed by reading the main agent's tools, and is refused for a specialist", async () => {
  const { api, repository } = await setup(api => { ids(api, rootId).tool_ids = [second, creationIds.findTimeTool]; });
  let since = api.calls.length;
  assert.equal(await repository.setToolApproval(rootId, creationIds.findTimeTool, true), true);
  assert.deepEqual(api.calls.slice(since).filter(call => call.method !== "GET").map(call => [`${call.method} ${call.path}`, call.body]), [[`PUT ${tool(rootId,creationIds.findTimeTool)}`, { approval_required: true }]]);
  // Accepted on the wire but not applied: the read disagrees, so it is unconfirmed and carries what was read.
  api.setWritesEnabled(false);
  const unconfirmed = await repository.setToolApproval(rootId, creationIds.findTimeTool, false).catch(error => error);
  assert.ok(unconfirmed instanceof WriteUnconfirmedError);assert.equal(unconfirmed.observed, true);
  api.setWritesEnabled(true);
  since = api.calls.length;
  await assert.rejects(repository.setToolApproval(specialistId, second, true), WriteRejectedError);
  assert.deepEqual(writes(api, since), []);
});

test("p12/ a snapshot save whose starting read fails changes nothing and is a rejection", async () => {
  const { api, repository } = await setup();
  api.failures.set("GET /api/v1/tools", 503);
  const since = api.calls.length;
  const error = await repository.saveResources(specialistId, "tools", [first]).catch(value => value);
  assert.ok(error instanceof WriteRejectedError);assert.deepEqual(writes(api, since), []);
  api.failures.delete("GET /api/v1/tools");
  // Answered as accepted but not applied: unconfirmed, with the saved state that was read.
  api.setWritesEnabled(false);
  const unapplied = await repository.saveResources(specialistId, "tools", [first]).catch(value => value);
  assert.ok(unapplied instanceof WriteUnconfirmedError);
  assert.deepEqual((unapplied.observed as { tools: AssignedResource[] }).tools.filter(item => item.assigned).map(item => item.id), [second]);
});

test("p12/ one catalog that cannot be read fails only its own section; the others and every count stay usable", async () => {
  const { api, repository } = await setup(api => { ids(api, specialistId).skill_ids = [creationIds.alphaSkill]; });
  api.failures.set("GET /api/v1/tools", 503);
  const read = await repository.resources(specialistId, signal());
  assert.deepEqual(failedSections(read), ["tools"]);
  // The failed section still knows how many are assigned (from the saved config), without names.
  assert.deepEqual(read.tools.map(item => [item.assigned, (item as AssignedResource).status]), [[true, "missing"]]);
  assert.deepEqual(read.skills.filter(item => item.assigned).map(item => item.name), ["Alpha skill"]);
  // Another section can still be changed, and a change to the failed one is refused before anything is sent.
  const since = api.calls.length;
  await repository.saveResources(specialistId, "skills", [creationIds.alphaSkill, creationIds.betaSkill]);
  assert.deepEqual(writes(api, since), [`PUT /api/v1/agents/${specialistId}/skills/${creationIds.betaSkill}`]);
  await assert.rejects(repository.changeTools(specialistId, { add: [first] }), WriteRejectedError);
  assert.deepEqual(writes(api, since), [`PUT /api/v1/agents/${specialistId}/skills/${creationIds.betaSkill}`]);
  // The saved config itself failing fails the whole read.
  api.failures.set(`GET /api/v1/agents/${specialistId}`, 503);
  await assert.rejects(repository.resources(specialistId, signal()));
});

test("p12/ a change is applied to the list saved at that moment, so another admin's assignment is kept", async () => {
  const { api, repository } = await setup(api => { ids(api, specialistId).skill_ids = [creationIds.alphaSkill];ids(api, specialistId).guardrail_ids = [creationIds.piiGuardrail];api.state.catalogs.guardrails.push(tenantGuardrail("tone-check", "Tone check", "", false)); });
  await repository.resources(specialistId, signal());
  // After this page's read, someone else assigns Beta skill and Safety review.
  ids(api, specialistId).skill_ids = [creationIds.alphaSkill, creationIds.betaSkill];
  ids(api, specialistId).guardrail_ids = [creationIds.piiGuardrail, creationIds.safetyGuardrail];
  let since = api.calls.length;
  const skills = await repository.changeResources(specialistId, "skills", { remove: [creationIds.alphaSkill] });
  assert.deepEqual(writes(api,since),[`DELETE /api/v1/agents/${specialistId}/skills/${creationIds.alphaSkill}`]);
  assert.deepEqual(skills.skills.filter(item => item.assigned).map(item => item.name), ["Beta skill"]);
  since = api.calls.length;
  const guardrails = await repository.changeResources(specialistId, "guardrails", { add: ["tone-check"] });
  assert.deepEqual(writes(api, since), [`PUT ${guardrail(specialistId, "tone-check")}`], "nothing is detached");
  assert.deepEqual(guardrails.guardrails.filter(item => item.assigned).map(item => item.id).sort(), [creationIds.piiGuardrail, creationIds.safetyGuardrail, "tone-check"].sort());
  // Already in the requested state: nothing is sent.
  since = api.calls.length;
  await repository.changeResources(specialistId, "skills", { add: [creationIds.betaSkill], remove: [creationIds.alphaSkill] });
  assert.deepEqual(writes(api, since), []);
});

test("p12/ only what can be assigned here is accepted; an assigned item that became unavailable does not block other changes", async () => {
  const off = "a1000000-0000-4000-8000-0000000000e9", elsewhere = "a1000000-0000-4000-8000-0000000000e3";
  const { api, repository } = await setup(api => {
    api.state.catalogs.tools.push({ id: off, name: "Off", description: "", available: true, enabled: false }, { id: elsewhere, name: "Elsewhere", description: "", available: false });
    ids(api, specialistId).tool_ids = [second, elsewhere];
  });
  for (const tool of [off, elsewhere + "0", "not-a-tool"]) {
    const since = api.calls.length;
    await assert.rejects(repository.changeResources(specialistId, "tools", { add: [tool] }), (error: unknown) => error instanceof WriteRejectedError && /unavailable/.test(error.message));
    assert.deepEqual(writes(api, since), []);
  }
  const result = await repository.changeResources(specialistId, "tools", { add: [first] });
  assert.deepEqual(ids(api, specialistId).tool_ids, [second, elsewhere, first]);
  assert.equal((result.tools.find(item => item.id === elsewhere) as AssignedResource | undefined)?.status, "unavailable");
  // The whole-list save refuses a duplicate ID.
  await assert.rejects(repository.saveResources(specialistId, "tools", [first, first]), WriteRejectedError);
});

test("p12/ reads ask for disabled and unavailable records, page knowledge bases, and name a tool by display name, label, then name", async () => {
  const many = Array.from({ length: 130 }, (_, index) => ({ id: `b1000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `Base ${index + 1}`, description: "", available: index !== 4 }));
  const { api, repository } = await setup(api => {
    api.state.catalogs.knowledgeBases.length = 0;api.state.catalogs.knowledgeBases.push(...many);
    ids(api, specialistId).knowledge_base_ids = [many[4].id, many[124].id];
    api.state.catalogs.tools.push({ id: "c1000000-0000-4000-8000-000000000001", name: "internal_a", label: "Label A", display_name: "Display A", description: "", available: true }, { id: "c1000000-0000-4000-8000-000000000002", name: "internal_b", label: "Label B", description: "", available: true }, { id: "c1000000-0000-4000-8000-000000000003", name: "Off", description: "", available: true, enabled: false });
    api.state.catalogs.skills.push({ id: "c1000000-0000-4000-8000-000000000004", name: "Scoped skill", description: "", available: false, default_for_new_agent: false });
    ids(api, rootId).tool_ids = [second, "c1000000-0000-4000-8000-000000000003"];ids(api, rootId).skill_ids = ["c1000000-0000-4000-8000-000000000004"];
  });
  const since = api.calls.length;
  const read = await repository.resources(rootId, signal()), sub = await repository.resources(specialistId, signal());
  // Knowledge bases: every page, including the one unavailable here, so an assigned one is never "no longer in the catalog".
  assert.equal(sub["knowledge-bases"].length, 130);
  assert.deepEqual(sub["knowledge-bases"].filter(item => item.assigned).map(item => [item.name, (item as AssignedResource).status]), [["Base 5", "unavailable"], ["Base 125", "available"]]);
  const pages = api.calls.slice(since).filter(call => call.path === "/api/v1/knowledge-bases").map(call => call.search);
  assert.ok(pages.every(search => /include_unavailable=true/.test(search ?? "")) && pages.some(search => /offset=100/.test(search ?? "")), JSON.stringify(pages));
  // Disabled or scope-unavailable records that are assigned keep their names: the reads ask for them.
  assert.deepEqual(read.tools.filter(item => item.assigned).map(item => [item.name, (item as AssignedResource).status]), [["Same tool name", "available"], ["Off", "unavailable"]]);
  assert.deepEqual(read.skills.filter(item => item.assigned).map(item => [item.name, (item as AssignedResource).status]), [["Scoped skill", "unavailable"]]);
  assert.equal((read.tools.find(item => item.name === "Off") as AssignedResource).approval, false, "the main agent's own tool list includes the disabled tool");
  assert.deepEqual(read.tools.filter(item => item.id.startsWith("c1000000")).map(item => item.name), ["Display A", "internal_b", "Off"]);
  // Past the first page can be assigned.
  await repository.changeResources(specialistId, "knowledge-bases", { add: [many[129].id] });
  assert.ok(ids(api, specialistId).knowledge_base_ids.includes(many[129].id));
});

test("p12/ changes to different sections of one agent are written one after the other", async () => {
  const { api, repository } = await setup();
  const hold = api.hold(subPatch), since = api.calls.length;
  const skills = repository.changeResources(specialistId, "skills", { add: [creationIds.alphaSkill] }), bases = repository.changeResources(specialistId, "knowledge-bases", { add: [creationIds.policiesKb] }), rails = repository.changeResources(specialistId, "guardrails", { add: [creationIds.piiGuardrail] });
  await hold.held;
  await new Promise(done => setTimeout(done, 30));
  assert.deepEqual(writes(api, since), [subPatch], "the other two wait in the agent's queue");
  hold.release();
  await Promise.all([skills, bases, rails]);
  assert.deepEqual(writes(api, since), [subPatch, `PUT /api/v1/agents/${specialistId}/knowledge-bases/${creationIds.policiesKb}`, `PUT ${guardrail(specialistId, creationIds.piiGuardrail)}`]);
  assert.deepEqual(ids(api,specialistId).skill_ids,[creationIds.alphaSkill]);assert.deepEqual(ids(api,specialistId).knowledge_base_ids,[creationIds.policiesKb]);
});

test("p12/ a change reads its own section again and nothing else; a full read asks every list for disabled records", async () => {
  const { api, repository } = await setup();
  let since = api.calls.length;
  await repository.resources(rootId, signal());
  const full = api.calls.slice(since).filter(call => call.method === "GET");
  assert.equal(full.find(call => call.path === `/api/v1/agents/${rootId}/tools`)?.search, "?include_unavailable=true");
  assert.equal(full.find(call => call.path === "/api/v1/tools")?.search, "?include_unavailable=true");
  assert.equal(full.find(call => call.path === "/api/v1/skills")?.search, "?include_unavailable=true");
  assert.equal(full.find(call => call.path === "/api/v1/artifact-types")?.search, "?include_unavailable=true");
  since = api.calls.length;
  const result = await repository.changeResources(rootId, "skills", { add: [creationIds.alphaSkill] });
  const paths = api.calls.slice(since).filter(call => call.method === "GET").map(call => call.path);
  assert.deepEqual([...new Set(paths)].sort(), [`/api/v1/agents/${rootId}/skills`, "/api/v1/skills"].sort());
  // The sections that were not read again are still complete in the result.
  assert.equal(result.tools.length, 4);assert.equal(result.guardrails.length, 2);
});

test("p12/ knowledge-base paging ends, and reads everything it can, when the server ignores the offset or caps the limit", async () => {
  const many = Array.from({ length: 130 }, (_, index) => ({ id: `b2000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `Base ${index + 1}`, description: "", available: true }));
  const seed = (api: ReturnType<typeof sdkApiFixture>) => { api.state.catalogs.knowledgeBases.length = 0;api.state.catalogs.knowledgeBases.push(...many); };
  const pages = (api: ReturnType<typeof sdkApiFixture>, since: number) => api.calls.slice(since).filter(call => call.path === "/api/v1/knowledge-bases").map(call => new URLSearchParams(call.search ?? "").get("offset"));
  // The limit is capped at 40: every page is followed from where the last one ended, so all 130 arrive.
  let { api, repository } = await setup(api => { seed(api);knowledgeBasePaging(api.state).cap = 40; });
  let since = api.calls.length;
  assert.equal((await repository.resources(specialistId, signal()))["knowledge-bases"].length, 130);
  assert.deepEqual(pages(api, since), ["0", "40", "80", "120", "130"]);
  // The offset is ignored: the second page brings nothing new, and the loop ends there with the first 100.
  ({ api, repository } = await setup(api => { seed(api);knowledgeBasePaging(api.state).ignoreOffset = true; }));
  since = api.calls.length;
  assert.equal((await repository.resources(specialistId, signal()))["knowledge-bases"].length, 100);
  assert.deepEqual(pages(api, since), ["0", "100"]);
  // A well-behaved server: three requests, the last one empty.
  ({ api, repository } = await setup(seed));
  since = api.calls.length;
  assert.equal((await repository.resources(specialistId, signal()))["knowledge-bases"].length, 130);
  assert.deepEqual(pages(api, since), ["0", "100", "130"]);
});

test("p12/ an approval change is what later reads of other sections show; an unconfirmed one makes the next read fetch tools again", async () => {
  const { api, repository } = await setup(api => { ids(api, rootId).tool_ids = [second, creationIds.findTimeTool]; });
  const approvalOf = (read: Awaited<ReturnType<typeof repository.resources>>) => (read.tools.find(item => item.id === creationIds.findTimeTool) as AssignedResource).approval;
  assert.equal(approvalOf(await repository.resources(rootId, signal())), false);
  await repository.setToolApproval(rootId, creationIds.findTimeTool, true);
  // A change in another section reuses the tools read, which must carry the new approval.
  let since = api.calls.length;
  assert.equal(approvalOf(await repository.changeResources(rootId, "skills", { add: [creationIds.alphaSkill] })), true);
  assert.equal(api.calls.slice(since).some(call => call.path === `/api/v1/agents/${rootId}/tools`), false, "a skill change reuses the confirmed tool approval");
  await repository.setToolApproval(rootId, creationIds.findTimeTool, false);
  assert.equal(approvalOf(await repository.changeResources(rootId, "skills", { remove: [creationIds.alphaSkill] })), false);
  // Accepted, but the confirming read fails: the saved value is unknown, so the next read of any section reads tools again.
  api.failAfter({ write: `PUT ${tool(rootId,creationIds.findTimeTool)}`, read: `GET /api/v1/agents/${rootId}/tools`, status: 503 });
  await assert.rejects(repository.setToolApproval(rootId, creationIds.findTimeTool, true), WriteUnconfirmedError);
  since = api.calls.length;
  assert.equal(approvalOf(await repository.changeResources(rootId, "skills", { add: [creationIds.betaSkill] })), true);
  assert.equal(api.calls.slice(since).some(call => call.path === `/api/v1/agents/${rootId}/tools`), true);
});

test("a concurrent assignment arriving after the read survives an unrelated add",async()=>{
 const {api,repository}=await setup(api=>{ids(api,specialistId).skill_ids=[];});
 let changed=false;api.setBeforeRequest(async call=>{if(call.method==="PUT"&&call.path.endsWith(`/skills/${creationIds.alphaSkill}`)&&!changed){changed=true;ids(api,specialistId).skill_ids=[creationIds.betaSkill];}});
 await assert.rejects(repository.changeResources(specialistId,"skills",{add:[creationIds.alphaSkill]}),WriteUnconfirmedError);
 assert.deepEqual(ids(api,specialistId).skill_ids.sort(),[creationIds.alphaSkill,creationIds.betaSkill].sort());
 assert.equal(api.calls.some(call=>call.method==="DELETE"&&call.path.includes("/skills/")),false);
});
