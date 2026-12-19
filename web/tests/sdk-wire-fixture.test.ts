import { listAgentsApiV1AgentsGet, getAgentApiV1AgentsAgentIdGet, listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet, listAgentToolsApiV1AgentsAgentIdToolsGet, deleteAgentApiV1AgentsAgentIdDelete } from "@es-agentflow/sdk";
import { definitionClient } from "../src/lib/agents/definition-client.ts";
import { scopedCoreSession } from "../src/lib/scoped-core-session.ts";
import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { createDemoAgentsRepository } from "../src/lib/demo-agents-repository.ts";
import { AgentOperationUnavailableError } from "../src/lib/agents/errors.ts";
import { agentOperationNames } from "../src/lib/agents/repository.ts";
import { composeSaveSteps, defineAgentScene } from "../src/lib/agents/scenes/registry.ts";
import { reflects, unappliedFields, type AgentFields } from "../src/lib/agents/fields.ts";
import { WriteRejectedError, WriteUnconfirmedError } from "../src/lib/agents/write-outcome.ts";
import { outcomeOf } from "../src/lib/agents/write-outcome.ts";
import { authorizedPath, isWrite, rootId, sdkApiFixture, specialistId, wireDomains } from "./fixtures/sdk-agents-api.ts";
import { parseAgentDetail } from "../src/lib/responses/agents.ts";

// The fixture is synthetic. These tests prove only that its controls behave as documented and
// that its responses satisfy the installed SDK's parsers.
function fixtureAgents(session: ReturnType<typeof fixtureSession>, fetcher: typeof fetch) {
  const request = scopedCoreSession(session, null, fetcher)(new AbortController().signal);
  return {
    ...definitionClient(request).agents,
    list: async () => (await listAgentsApiV1AgentsGet(request())).data,
    retrieve: async (agent_id: string) => (await getAgentApiV1AgentsAgentIdGet({ ...request(), path: { agent_id } })).data,
    subagents: { list: async (agent_id: string, query: { include_unavailable: boolean }) =>
      (await listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet({ ...request(), path: { agent_id }, query })).data },
    tools: { list: async (agent_id: string) => (await listAgentToolsApiV1AgentsAgentIdToolsGet({ ...request(), path: { agent_id } })).data },
    delete: async (agent_id: string) => deleteAgentApiV1AgentsAgentIdDelete({ ...request(), path: { agent_id } }),
  };
}

function setup(api = sdkApiFixture()) {
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher });
  return { api, client, agents: fixtureAgents(client, api.fetcher), repository };
}
const signal = () => new AbortController().signal;
const subPath = `/api/v1/agents/${specialistId}`;

test("Core agent detail metadata does not prevent saved settings and assignments from loading", async () => {
  const api = sdkApiFixture(), read = api.fetcher;
  api.fetcher = async (input, init) => {
    const response = await read(input, init);
    const path = new URL(input instanceof Request ? input.url : input).pathname;
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    if (!response.ok || method !== "GET" || path !== subPath) return response;
    return Response.json({ ...await response.json(), keep_messages: 20, revision: 7 });
  };
  const { repository } = setup(api);
  await repository.list(signal());
  const detail = await repository.detail(specialistId, signal());
  assert.equal(detail.config.description, "Authoritative saved description");
  assert.equal(repository.cachedAgentConfig(specialistId)?.keep_messages, 20);
  assert.equal(repository.cachedAgentConfig(specialistId)?.revision, 7);
  const resources = await repository.resources(specialistId, signal());
  assert.equal(resources.tools.filter(item => item.assigned).length, 1);
  assert.equal(api.calls.every(call => !isWrite(call)), true);
});

test("Core agent detail metadata remains validated and older responses remain readable", async () => {
  const { agents } = setup(), detail = await agents.retrieve(specialistId);
  for (const [key, value] of [["keep_messages", 1.5], ["revision", "7"]] as const) {
    assert.throws(() => parseAgentDetail({ ...detail, [key]: value }), new RegExp(`${key} must be an integer`));
  }
  assert.throws(() => parseAgentDetail({ ...detail, unexpected_setting: true }), /unsupported field unexpected_setting/);
  const legacy: Record<string, unknown> = { ...detail };
  delete legacy.keep_messages;delete legacy.revision;
  assert.equal(parseAgentDetail(legacy).id, specialistId);
});

test("a legacy agent can be edited without sending retired settings back to Core", async () => {
  const api = sdkApiFixture();
  const fetchFromFixture = api.fetcher;
  api.fetcher = async (input, init) => {
    const response = await fetchFromFixture(input, init);
    const path = new URL(input instanceof Request ? input.url : input).pathname;
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    if (!response.ok || method !== "GET" || path !== subPath) return response;
    const body = await response.json();
    return Response.json({
      ...body,
      enable_reflection: true,
      max_reflection_attempts: 2,
      reflection_model: "legacy-reviewer",
      reflection_criteria: "Cite the source",
      resolved_llm_config: { ...body.resolved_llm_config, reflection_model: "legacy-reviewer" },
    });
  };
  const { repository } = setup(api);
  await repository.list(signal());
  const detail = await repository.detail(specialistId, signal());
  const saved = await repository.saveConfig(specialistId, { ...detail.config, description: "Updated agent description" });

  assert.equal(saved.config.description, "Updated agent description");
  assert.deepEqual(api.calls.filter(isWrite).map(call => call.body), [{ description: "Updated agent description" }]);
});

test("failNth stops a multi-step save at the chosen write and leaves earlier writes committed", async () => {
  const { api, repository } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  api.failNth(isWrite, 2);
  await assert.rejects(repository.saveConfig(specialistId, { ...detail.config, name: "Renamed", description: "Changed" }));
  assert.equal(api.sub.display_name, "Renamed", "the first write was accepted");assert.equal(api.configs[specialistId].description, "Authoritative saved description", "the second write was refused");
  assert.deepEqual(api.calls.filter(isWrite).map(call => call.method), ["PATCH", "PATCH"]);
  const saved = await repository.saveConfig(specialistId, { ...(await repository.detail(specialistId, signal())).config, description: "Changed" });
  assert.equal(saved.config.description, "Changed", "the rule fires once");
});
test("failAfter accepts a write and fails only its confirming read", async () => {
  const { api, repository } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  api.failAfter({ write: `PATCH ${subPath}`, read: `GET ${subPath}` });
  await assert.rejects(repository.saveConfig(specialistId, { ...detail.config, description: "Accepted description" }));
  assert.equal(api.configs[specialistId].description, "Accepted description", "the write stays applied");
  assert.equal((await repository.detail(specialistId, signal())).config.description, "Accepted description", "a later read succeeds");
});
test("hold delivers an earlier response after a newer request has finished", async () => {
  const { api, agents } = setup();const order: string[] = [];
  const stale = api.hold("GET /api/v1/agents");
  const first = agents.list().then(agents => { order.push(`first:${agents.length}`); });
  await stale.held;api.roots.splice(0);
  await agents.list().then(agents => { order.push(`second:${agents.length}`); });
  stale.release();await first;
  assert.deepEqual(order, ["second:1", "first:2"], "the held answer carries the state from when it was processed");
});
test("reorder makes the first matching response arrive after the next one without manual gates", async () => {
  const { api, agents } = setup();const order: string[] = [];
  api.reorder("GET /api/v1/agents");
  await Promise.all([agents.list().then(() => order.push("first")), agents.list().then(() => order.push("second"))]);
  assert.deepEqual(order, ["second", "first"]);
  await agents.list();assert.equal(api.callsSince(0, "GET /api/v1/agents").length, 3);
});
test("synthetic create, preview and delete responses satisfy the installed SDK parsers", async () => {
  const { api, agents } = setup();
  const created = await agents.create({parent_ids:[rootId], name: "new-specialist", description: "Created through the SDK", label: "New specialist", tool_ids: [], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], verbosity: "low",
    prompt_block_ids: ["instructions"], block_mutations: [{ action: "create", block_id: "instructions", block_type: "static", body: "Be brief.", description: "Instructions", message: "system", mode: "cached", scope: "conversation", tags: [] }] });
  assert.notEqual(created.id, specialistId);assert.equal(created.display_name, "New specialist");
  assert.deepEqual((await agents.subagents.list(rootId, { include_unavailable: true })).map(agent => agent.id), [specialistId, created.id]);
  const config = await agents.retrieve(created.id);
  assert.equal(config.verbosity, "low");assert.deepEqual(await agents.tools.list(created.id), []);assert.deepEqual(config.agents.map(parent=>parent.id), [rootId]);
  const blocks = await agents.prompts.get(created.id);
  assert.equal(blocks.blocks[0].body, "Be brief.");assert.equal(blocks.blocks[0].id,"instructions");
  assert.equal((await agents.prompts.preview(created.id, { prompt_config:{prompt_block_ids: ["instructions"]} })).system_prompt, "Be brief.");
  assert.equal((await agents.prompts.preview(created.id, { invocation_mode: "delegated" })).invocation_mode, "delegated");
  assert.equal((await agents.new_agent_template()).prompt_block_ids.length, 1);
  const prospective = await agents.preview({ name: "draft", description: "Draft", voice: "friendly", style: "balanced", verbosity: "high", invocation_mode: "direct", prompt_config: { prompt_block_ids: ["instructions"] } });
  assert.deepEqual(prospective.rendered_blocks, [{ block_id: "instructions", body: "Authoritative saved instructions." }]);
  await agents.delete(created.id);
  assert.deepEqual((await agents.subagents.list(rootId, { include_unavailable: true })).map(agent => agent.id), [specialistId]);
  await assert.rejects(agents.retrieve(created.id));
  assert.equal(api.calls.filter(isWrite).at(-1)?.method, "DELETE");
});
test("an unhandled endpoint answers 404 instead of a guessed shape", async () => {
  const {api}=setup();assert.equal((await api.fetcher("https://sdk.example.invalid/api/v1/not-a-resource")).status,404);
});
test("operations without an implementation reject by name, and preview mode invents no others", async () => {
  // P17 implemented `deleteAgent` in the SDK repository; preview mode still lacks it and rejects it by name.
  const demo = createDemoAgentsRepository(async () => Response.json({})) as unknown as Record<string, unknown>;
  assert.equal(demo.mode, "demo");assert.equal(demo.contextKey, undefined, "a data property is not turned into a function");
  assert.equal(demo.notAnOperation, undefined, "a typo is undefined, not a function");assert.equal("then" in demo, false);
  assert.deepEqual(agentOperationNames().filter(name => typeof demo[name] !== "function"), [], "every contract operation exists in preview mode");
  assert.ok(agentOperationNames().includes("updateAgentFields") && !agentOperationNames().includes("mode"));
  await assert.rejects((demo.createSpecialist as () => Promise<unknown>)(), (error: unknown) => error instanceof AgentOperationUnavailableError && error.operation === "createSpecialist");  await assert.rejects((demo.deleteAgent as (id: string) => Promise<unknown>)(specialistId), (error: unknown) => error instanceof AgentOperationUnavailableError && error.operation === "deleteAgent");
});

// ---- accepted-but-unconfirmed classification in the SDK repository ---------------------------

test("a failed confirming read is unconfirmed, and a refused write is rejected, for every existing save", async () => {
  const cases: { name: string; write: string; read: string; scope?: boolean; run(repository: ReturnType<typeof setup>["repository"], detail: Awaited<ReturnType<ReturnType<typeof setup>["repository"]["detail"]>>): Promise<unknown>; landed(api: ReturnType<typeof setup>["api"]): boolean }[] = [
    { name: "config", write: `PATCH ${subPath}`, read: `GET ${subPath}`, run: (repository, detail) => repository.saveConfig(specialistId, { ...detail.config, description: "Accepted" }), landed: api => api.configs[specialistId].description === "Accepted" },
    { name: "instructions", write: `PUT ${subPath}/prompt-blocks`, read: `GET ${subPath}/prompt-blocks`, run: repository => repository.saveInstructions(specialistId, "Accepted text"), landed: api => api.block.body === "Accepted text" },
    { name: "resources", write: `DELETE ${subPath}/tools/90000000-0000-4000-8000-000000000011`, read: "GET /api/v1/tools", run: repository => repository.saveResources(specialistId, "tools", []), landed: api => api.configs[specialistId].tool_ids.length === 0 },
    { name: "fields", write: `PATCH ${subPath}`, read: `GET ${subPath}`, run: repository => repository.updateAgentFields(specialistId, { verbosity: "low" }), landed: api => api.configs[specialistId].verbosity === "low" },
  ];
  for (const item of cases) {
    const accepted = setup();await accepted.repository.list(signal());const detail = await accepted.repository.detail(specialistId, signal());
    if (item.name === "resources") await accepted.repository.resources(specialistId, signal());
    accepted.api.failAfter({ write: item.write, read: item.read });
    const outcome = await outcomeOf(() => item.run(accepted.repository, detail));
    assert.equal(outcome.status, "unconfirmed", `${item.name}: accepted write, failed read`);assert.equal(item.landed(accepted.api), true, `${item.name}: the write is on the wire`);
    const refused = setup();await refused.repository.list(signal());const before = await refused.repository.detail(specialistId, signal());
    refused.api.failures.set(item.write, 422);
    assert.equal((await outcomeOf(() => item.run(refused.repository, before))).status, "rejected", `${item.name}: refused write`);assert.equal(item.landed(refused.api), false);
    const ignored = setup();await ignored.repository.list(signal());const saved = await ignored.repository.detail(specialistId, signal());
    ignored.api.setWritesEnabled(false);
    assert.equal((await outcomeOf(() => item.run(ignored.repository, saved))).status, "unconfirmed", `${item.name}: read disagrees with the accepted write`);
  }
});
test("availability and a two-write config save report what was accepted", async () => {
  const scoped = (() => { const api = sdkApiFixture();const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });return { api, repository: createSdkAgentsRepository({ client, providerId: "standalone", scope: authorizedPath, fetch: api.fetcher }) }; })();
  await scoped.repository.list(signal());
  scoped.api.failAfter({ write: "PUT /api/v1/admin/scopes/resource-bindings", read: /effective-config/ });
  assert.equal((await outcomeOf(() => scoped.repository.setAvailability(specialistId, false))).status, "unconfirmed");
  assert.equal(scoped.api.effective.resource_bindings.length, 1, "the binding was written");
  const { api, repository } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  api.failNth(isWrite, 2);
  const partial = await outcomeOf(() => repository.saveConfig(specialistId, { ...detail.config, name: "Renamed", description: "Changed" }));
  assert.equal(partial.status, "unconfirmed", "the name was saved before the second write failed, so this is not a clean rejection");assert.equal(api.sub.display_name, "Renamed");
  const clean = setup();await clean.repository.list(signal());const original = await clean.repository.detail(specialistId, signal());
  clean.api.failNth(isWrite, 1, 422);
  assert.equal((await outcomeOf(() => clean.repository.saveConfig(specialistId, { ...original.config, name: "Renamed", description: "Changed" }))).status, "rejected", "nothing was accepted");
});

// ---- fixture gaps ----------------------------------------------------------------------------

test("an agent PATCH merges llm_config per key, removes nulls and keeps the list row in step", async () => {
  const { api, agents } = setup();
  await agents.update(specialistId, { llm_config: { model: "other-model", reasoning: null }, description: "Row and config" });
  const config = await agents.retrieve(specialistId);
  assert.equal(config.llm_config.model, "other-model");assert.equal(config.llm_config.temperature, 0.35, "an unsent key is kept");assert.equal(config.llm_config.reasoning, undefined, "null removes a key");
  const [row] = await agents.subagents.list(rootId, { include_unavailable: true });
  assert.equal(row.description, "Row and config");assert.equal(row.tool_count, 1);
  await agents.update(rootId, { llm_config: { model: "root-model" } });
  assert.equal(api.configs[rootId].llm_config.temperature, 0.35);assert.equal(api.configs[rootId].llm_config.model, "root-model");
});
test("guardrail routes resolve the agent by its own ID, and a root still answers non-GET requests", async () => {
  const api = sdkApiFixture();const seen: (string | undefined)[] = [];
  api.setBeforeRequest(async () => {});
  const probe = { name: "probe", handle(request: { agent: { id: string; sub: boolean; rest: string } | null }) { seen.push(request.agent ? `${request.agent.id}:${request.agent.sub}:${request.agent.rest}` : undefined);return undefined; } };
  (wireDomains as unknown as unknown[]).unshift(probe);
  try {
    await api.fetcher(`https://sdk.example.invalid/api/v1/agents/${specialistId}/guardrails/pii`, { method: "PUT" });
    await api.fetcher(`https://sdk.example.invalid/api/v1/agents/${rootId}/knowledge-bases`, {});
    await api.fetcher("https://sdk.example.invalid/api/v1/agents/unknown-agent/guardrails", {});
  } finally { (wireDomains as unknown as unknown[]).shift(); }
  assert.deepEqual(seen, [`${specialistId}:true:/guardrails/pii`, `${rootId}:false:/knowledge-bases`, undefined]);
  const answered = await api.fetcher(`https://sdk.example.invalid/api/v1/agents/${rootId}`, { method: "PATCH", body: "{}" });
  assert.equal(answered.status, 200);assert.equal((await answered.json() as { id: string }).id, rootId);
});
test("a reorder with no second request answers and records the misuse instead of hanging", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { api, agents } = setup();
  api.reorder("GET /api/v1/agents");
  const only = agents.list();
  for (let turn = 0; turn < 20; turn++) await Promise.resolve();
  context.mock.timers.tick(10_000);
  assert.equal((await only).length, 2);assert.match(api.problems.join(), /no later matching request/);
});

// ---- second review round ---------------------------------------------------------------------

test("the operation list matches the real repository's operations exactly", () => {
  const { repository } = setup();
  const real = Object.entries(repository).filter(([, value]) => typeof value === "function").map(([name]) => name).sort();
  assert.deepEqual([...agentOperationNames()].sort(), real);
});
test("a merged Config PATCH the server answers but does not apply is unconfirmed, never confirmed", async () => {
  const { api, repository } = setup();await repository.list(signal());await repository.detail(specialistId, signal());
  const scene = defineAgentScene({ id: "P02", hydrate: config => ({ "config.style": { verbosity: config.verbosity } }) as never, save: [{ domain: "config", kind: "fields", fields: () => ({ verbosity: "low", llm_config: { model: "next-model" } }) }] });
  const tools = defineAgentScene({ id: "P12", hydrate: config => ({ "resources.tools": config.tool_ids }) as never });
  const [step] = composeSaveSteps([scene, tools], { agentId: specialistId, specialist: true, repository }, ["config"]);
  api.setWritesEnabled(false);
  const ignored = await step.run({} as never, {} as never);
  assert.equal(ignored.status, "unconfirmed");assert.match(String(((ignored.status === "unconfirmed" && ignored.error) as Error).message), /not shown as saved: verbosity, llm_config.model/);
  assert.deepEqual(ignored.status === "unconfirmed" && ignored.observed, { "config.style": { verbosity: "high" } }, "the read that followed the write comes back as the observed slices");
  api.setWritesEnabled(true);
  assert.deepEqual(await step.run({} as never, {} as never), { status: "confirmed", value: { "config.style": { verbosity: "low" } } });
  assert.deepEqual(unappliedFields({ description: "x", label: "not in a config read", llm_config: { model: "m", reasoning: null }, tool_ids: ["a"] }, { description: "x", llm_config: { model: "m" }, tool_ids: ["a"] }), []);
  assert.deepEqual(unappliedFields({ llm_config: { reasoning: null }, tool_ids: [] }, { llm_config: { reasoning: { mode: "effort", effort: "high" } }, tool_ids: ["a"] }), ["llm_config.reasoning", "tool_ids"]);
});
test("a write is rejected only when no request left or the server refused it; otherwise it is unconfirmed", async () => {
  const run = async (prepare: (api: ReturnType<typeof setup>["api"]) => void, write: (repository: ReturnType<typeof setup>["repository"], detail: Awaited<ReturnType<ReturnType<typeof setup>["repository"]["detail"]>>) => Promise<unknown>) => {
    const { api, repository } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
    const since = api.calls.length;prepare(api);
    const outcome = await outcomeOf(() => write(repository, detail));
    return { outcome, error: outcome.status === "confirmed" ? null : outcome.error, writes: api.callsSince(since, isWrite).length };
  };
  const config = (repository: ReturnType<typeof setup>["repository"], detail: { config: Parameters<ReturnType<typeof setup>["repository"]["saveConfig"]>[1] }) => repository.saveConfig(specialistId, { ...detail.config, description: "Changed" });
  const server = await run(api => api.failures.set(`PATCH ${subPath}`, 503), config);
  assert.equal(server.outcome.status, "unconfirmed", "a 503 on the write proves nothing");assert.ok(server.error instanceof WriteUnconfirmedError);
  const network = await run(api => api.setBeforeRequest(async call => { if (call.method === "PATCH") throw new TypeError("Failed to fetch"); }), (repository) => repository.updateAgentFields(specialistId, { verbosity: "low" }));
  assert.equal(network.outcome.status, "unconfirmed", "a network failure after the request left proves nothing");assert.equal(network.writes, 1);
  const refused = await run(api => api.failures.set(`PATCH ${subPath}`, 409), config);
  assert.equal(refused.outcome.status, "rejected");
  const invalid = await run(() => {}, repository => repository.updateAgentFields(specialistId, { verbosity: "loud" as never }));
  assert.equal(invalid.outcome.status, "rejected", "the SDK refused the payload before sending");assert.equal(invalid.writes, 0);assert.ok(invalid.error instanceof WriteRejectedError);
  const local = await run(() => {}, repository => repository.saveResources(specialistId, "tools", ["missing"]));
  assert.equal(local.outcome.status, "rejected");assert.equal(local.writes, 0);
});
test("a hold's wait limit is configurable per hold and per fixture", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const api = sdkApiFixture({ waitLimitMs: 60_000 });
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const agents = fixtureAgents(client, api.fetcher);
  api.hold("GET /api/v1/agents");
  let settled = false;const long = agents.list().then(() => { settled = true; });
  for (let turn = 0; turn < 20; turn++) await Promise.resolve();
  context.mock.timers.tick(30_000);for (let turn = 0; turn < 20; turn++) await Promise.resolve();
  assert.equal(settled, false, "a long hold is not released early");assert.deepEqual(api.problems, []);
  context.mock.timers.tick(30_000);await long;assert.equal(api.problems.length, 1);
  api.hold("GET /api/v1/agents", { timeoutMs: 50 });
  const short = agents.list();for (let turn = 0; turn < 20; turn++) await Promise.resolve();
  context.mock.timers.tick(50);await short;assert.equal(api.problems.length, 2);
});

// ---- third review round ------------------------------------------------------------------------

test("a save the server normalises is confirmed, and a scene can say what counts as the same", async () => {
  assert.equal(reflects("Trailing space ", "Trailing space"), true);assert.equal(reflects("a", "b"), false);
  assert.equal(reflects("x ", "x"), true, "trimming explains it");assert.equal(reflects("x", " x "), false, "saved text with whitespace the client did not send is not the sent value");assert.equal(reflects("a  b", "a b"), false);
  assert.equal(reflects({}, { model: "m" }), false, "a sent empty object matches only an empty one");assert.equal(reflects({}, {}), true);
  assert.equal(reflects([1], ["1"]), false);assert.equal(reflects([1, "1"], ["1", 1]), true);assert.equal(reflects("x", 5), false);
  assert.equal(reflects(["t2", "t1"], ["t1", "t2"]), true, "a set of IDs in another order");assert.equal(reflects(["t1"], ["t1", "t2"]), false);
  assert.equal(reflects({ model: "m" }, { model: "m", temperature: 0.2 }), true, "keys the server adds do not matter");assert.equal(reflects({ model: "m" }, { model: "n" }), false);
  assert.equal(reflects(null, undefined), true);assert.equal(reflects([{ label: " a " }], [{ label: "a", icon: "star" }]), true);assert.equal(reflects(3, 3), true);assert.equal(reflects(3, "3"), false);
  assert.deepEqual(unappliedFields({ description: " x ", tool_ids: ["b", "a"], memory_policy: { min_score: 0.5 } }, { description: "x", tool_ids: ["a", "b"], memory_policy: { min_score: 0.5, archival_limit: 8 } }), []);
  assert.deepEqual(unappliedFields({ description: "Shout" }, { description: "SHOUT" }), ["description"]);
  assert.deepEqual(unappliedFields({ description: "Shout", llm_config: { model: "A" } }, { description: "SHOUT", llm_config: { model: "a" } }, (field, sent, stored) => field === "description" || field === "llm_config.model" ? String(sent).toLowerCase() === String(stored).toLowerCase() : undefined), []);
  // Through the real SDK repository, against a server that trims text and sorts IDs.
  const { api, repository } = setup();await repository.list(signal());await repository.detail(specialistId, signal());
  const normalising = { name: "normalising", patch(change: { fields: Record<string, unknown> }) { if (typeof change.fields.description === "string") change.fields.description = change.fields.description.trim();if (Array.isArray(change.fields.tool_ids)) change.fields.tool_ids = [...change.fields.tool_ids].sort();return undefined; } };
  (wireDomains as unknown as unknown[]).unshift(normalising);
  try {
    const config = await repository.updateAgentFields(specialistId, { description: "Trailing space ", tool_ids: ["90000000-0000-4000-8000-000000000011", "90000000-0000-4000-8000-000000000010"] } as AgentFields);
    assert.equal(config.description, "Trailing space", "the confirming read is what the caller adopts");
    assert.deepEqual([...api.configs[specialistId].tool_ids].sort(), ["90000000-0000-4000-8000-000000000010", "90000000-0000-4000-8000-000000000011"]);
    const detail = await repository.detail(specialistId, signal());
    const saved = await repository.saveConfig(specialistId, { ...detail.config, description: "Edited " }, { require_approval: true, tool_ids: ["90000000-0000-4000-8000-000000000011", "90000000-0000-4000-8000-000000000010"] } as AgentFields);
    assert.equal(saved.config.description, "Edited");const patches = api.calls.filter(call => call.method === "PATCH");
    assert.deepEqual(Object.keys(patches.at(-1)!.body).sort(), ["description", "require_approval"], "the Config form and contributed fields share one PATCH");assert.equal(patches.length, 2);
    await assert.rejects(repository.saveConfig(specialistId, saved.config, { description: "from another scene" }), /already saves/);
  } finally { (wireDomains as unknown as unknown[]).shift(); }
});

// ---- fifth review round ------------------------------------------------------------------------

test("an answered but unapplied Config or instructions save carries the state that was read back", async () => {
  const { api, repository } = setup();await repository.list(signal());const detail = await repository.detail(specialistId, signal());
  api.setWritesEnabled(false);
  const config = await outcomeOf(() => repository.saveConfig(specialistId, { ...detail.config, description: "Ignored" }));
  assert.equal(config.status, "unconfirmed");
  const seen = config.status === "unconfirmed" ? config.observed as { config: { description: string }; detail: { id: string; config: { description: string } } } : null;
  assert.equal(seen?.detail.id, specialistId);assert.equal(seen?.detail.config.description, "Authoritative saved description");assert.equal(seen?.config.description, "Authoritative saved description");
  const extra = await outcomeOf(() => repository.saveConfig(specialistId, detail.config, { require_approval: true }));
  assert.equal(extra.status === "unconfirmed" && (extra.observed as { config: { require_approval: boolean } }).config.require_approval, false);
  const text = await outcomeOf(() => repository.saveInstructions(specialistId, "Ignored text"));
  assert.equal(text.status === "unconfirmed" && (text.observed as { detail: { instructions: string } }).detail.instructions, "Authoritative saved instructions.");
  // The name is one request and the other fields another: the first can land while the second is ignored.
  const split = setup();await split.repository.list(signal());const before = await split.repository.detail(specialistId, signal());
  split.api.setBeforeRequest(async call => { split.api.setWritesEnabled(call.method !== "PATCH" || "display_name_override" in call.body); });
  const outcome = await outcomeOf(() => split.repository.saveConfig(specialistId, { ...before.config, name: "Renamed", description: "Ignored" }));
  const read = outcome.status === "unconfirmed" ? outcome.observed as { detail: { config: { name: string; description: string } } } : null;
  assert.equal(read?.detail.config.name, "Renamed", "the read shows which part landed");assert.equal(read?.detail.config.description, "Authoritative saved description");
});

test("a read that must show what a save changed re-reads the agent's name; an ordinary read does not", async () => {
  const { api, repository } = setup();await repository.list(signal());await repository.detail(specialistId, signal());
  // The name changes on the server without this repository seeing the answer.
  api.sub.display_name = "Renamed elsewhere";api.sub.description = "Row description elsewhere";
  let since = api.calls.length;
  assert.equal((await repository.detail(specialistId, signal())).config.name, "SDK Specialist", "the ordinary read keeps the catalog row's name");
  assert.equal(api.callsSince(since, `GET ${subPath}`).length, 1, "the SDK 3 detail read uses the stable agent ID");
  since = api.calls.length;
  assert.equal((await repository.detail(specialistId, signal(), { refreshIdentity: true })).config.name, "Renamed elsewhere");
  assert.equal(api.callsSince(since, `GET ${subPath}`).length, 1);
  assert.equal((await repository.detail(specialistId, signal())).config.name, "Renamed elsewhere", "later reads use the refreshed row");
});
