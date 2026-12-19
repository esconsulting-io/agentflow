import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { agentPath, parseAgentsRoute, validateAgentConfig, visibleAgents } from "../src/lib/agents.ts";
import { createDemoAgentsRepository } from "../src/lib/demo-agents-repository.ts";

const fixture = JSON.parse(await readFile(new URL("../public/demo/agents.json", import.meta.url), "utf8"));
const appointment = "10000000-0000-4000-8000-000000000002";
const inherited = "10000000-0000-4000-8000-000000000003";
const signal = () => new AbortController().signal;
function repository(data = structuredClone(fixture)) {
  return createDemoAgentsRepository((async () => Response.json(data)) as typeof fetch);
}

test("agent routes distinguish list, permanent-ID sections, and invalid destinations", () => {
  const detail = parseAgentsRoute(agentPath(appointment, "tools"), "?q=book&sort=description&dir=desc&scope=customer-success");
  assert.equal(detail.agentId, appointment);assert.equal(detail.section, "tools");assert.equal(detail.query, "book");
  assert.equal(detail.sort, "description");assert.equal(detail.direction, "desc");
  assert.equal(parseAgentsRoute("/configuration/agents").kind, "list");
  for (const suffix of ["/../../outside", "/Appointment Scheduler/config", `/${appointment}/tools/extra`, `/${appointment}/integrations`]) assert.equal(parseAgentsRoute("/configuration/agents" + suffix).kind, "unknown");
  assert.equal(parseAgentsRoute("/configuration/agents-extra").kind, "other");
  assert.equal(parseAgentsRoute("/configuration/agents", "?sort=__proto__&dir=garbage").sort, "name");
});

test("agent search normalizes outer spaces and case and includes descriptions without changing source order", () => {
  const agents = fixture.agents;
  const original = agents.map((a: { id: string }) => a.id);
  assert.deepEqual(visibleAgents(agents, { query: "  APPOINTMENT  ", sort: "name", direction: "asc" }).map(a => a.id), [appointment]);
  assert.deepEqual(visibleAgents(agents, { query: "common issues", sort: "name", direction: "asc" }).map(a => a.id), [inherited]);
  assert.equal(visibleAgents(agents, { query: "no such agent", sort: "name", direction: "asc" }).length, 0);
  assert.deepEqual(agents.map((a: { id: string }) => a.id), original);
});

test("both adopted sortable columns return the actual ascending and descending record order", () => {
  for (const sort of ["name", "description"] as const) {
    const ascending = visibleAgents(fixture.agents, { query: "", sort, direction: "asc" });
    const descending = visibleAgents(fixture.agents, { query: "", sort, direction: "desc" });
    assert.deepEqual(descending.map(a => a.id), ascending.map(a => a.id).reverse());
    for (let i = 1; i < ascending.length; i++) assert.ok(ascending[i - 1][sort].localeCompare(ascending[i][sort]) <= 0);
  }
});

test("demo reads forward cancellation and reject wrong-agent and malformed catalog responses", async () => {
  const controller = new AbortController();let received: AbortSignal | null | undefined;
  const client = createDemoAgentsRepository((async (_url, init) => { received = init?.signal;return Response.json(fixture); }) as typeof fetch);
  await client.list(controller.signal);assert.equal(received, controller.signal);
  const wrong = structuredClone(fixture);wrong.details[appointment].id = inherited;
  await assert.rejects(repository(wrong).detail(appointment, signal()), /does not match/);
  const invalid = structuredClone(fixture);invalid.agents[1].available = "true";
  await assert.rejects(repository(invalid).list(signal()), /Invalid agent/);
  const duplicate = structuredClone(fixture);duplicate.agents.push(duplicate.agents[0]);
  await assert.rejects(repository(duplicate).list(signal()), /Duplicate agent/);
});

test("a failed catalog read remains an error and a subsequent successful read can recover", async () => {
  let failed = true;
  const client = createDemoAgentsRepository((async () => failed ? new Response("unavailable", { status: 503 }) : Response.json(fixture)) as typeof fetch);
  await assert.rejects(client.list(signal()), /unavailable/);failed = false;
  assert.equal((await client.list(signal())).agents.length, 8);
});

test("demo config and instruction saves retain independent section drafts and return independent copies", async () => {
  const client = repository();await client.list(signal());const original = await client.detail(appointment, signal());
  const configured = await client.saveConfig(appointment, { ...original.config, name: "  Scheduling  ", model: "Reasoning model" });
  assert.equal(configured.config.name, "Scheduling");assert.equal(configured.instructions, original.instructions);
  assert.equal((await client.list(signal())).agents.find(a => a.id === appointment)?.name, "Scheduling");
  const instructed = await client.saveInstructions(appointment, "Confirm the timezone first.");
  assert.equal(instructed.config.model, "Reasoning model");assert.equal(instructed.instructions, "Confirm the timezone first.");
  instructed.config.name = "Unconfirmed local mutation";
  assert.equal((await client.detail(appointment, signal())).config.name, "Scheduling");
  await assert.rejects(client.saveConfig(appointment, { ...configured.config, name: "  " }), /Enter an agent name/);
  assert.equal((await client.detail(appointment, signal())).config.name, "Scheduling");
});

test("inherited and system agent settings cannot be changed through the demo repository", async () => {
  const client = repository();await client.list(signal());
  for (const id of [inherited, "10000000-0000-4000-8000-000000000008"]) {
    const value = await client.detail(id, signal());
    await assert.rejects(client.saveConfig(id, { ...value.config, name: "Overwritten" }), /read only/);
    await assert.rejects(client.saveInstructions(id, "Overwritten"), /read only/);
  }
});

test("assignment writes use resource IDs and reject unavailable selections without partial changes", async () => {
  const data = structuredClone(fixture);data.resources[appointment].tools[1].name = data.resources[appointment].tools[0].name;
  const client = repository(data);await client.list(signal());await client.resources(appointment, signal());
  const result = await client.saveResources(appointment, "tools", ["tools-2"]);
  assert.deepEqual(result.tools.filter(r => r.assigned).map(r => r.id), ["tools-2"]);
  await assert.rejects(client.saveResources(appointment, "tools", ["tools-1", "missing"]), /unavailable/);
  assert.deepEqual((await client.resources(appointment, signal())).tools.filter(r => r.assigned).map(r => r.id), ["tools-2"]);
  const row = data.resources[appointment].tools.find((row: { id: string }) => row.id === "tools-2");row.available = false;row.name = "Updated catalog name";
  const refreshed = (await client.resources(appointment, signal())).tools.find(r => r.id === "tools-2")!;
  assert.equal(refreshed.name, "Updated catalog name");assert.equal(refreshed.available, false);assert.equal(refreshed.assigned, true);
  await client.saveResources(appointment, "tools", ["tools-2"]);
  data.resources[appointment].tools = data.resources[appointment].tools.filter((row: { id: string }) => row.id !== "tools-2");
  assert.deepEqual((await client.resources(appointment, signal())).tools.filter(r => r.assigned).map(r => [r.id, r.available]), [["tools-2", false]]);
  await client.saveResources(appointment, "tools", []);
  assert.equal((await client.resources(appointment, signal())).tools.some(r => r.id === "tools-2"), false);
});

test("availability writes change only the selected agent and never disable the main agent", async () => {
  const client = repository();await client.list(signal());
  await assert.rejects(client.setAvailability("10000000-0000-4000-8000-000000000001", false), /cannot be changed/);
  const result = await client.setAvailability(inherited, false);
  assert.equal(result.available, false);assert.equal(result.availabilitySetAt, "Customer success");
  assert.equal((await client.list(signal())).agents.find(a => a.id === appointment)?.available, true);
});

test("agent name validation checks visible bounds after trimming", () => {
  const config = fixture.details[appointment].config;
  assert.equal(validateAgentConfig({ ...config, name: " x " }), null);
  assert.equal(validateAgentConfig({ ...config, name: "😀".repeat(120) }), null);
  assert.match(validateAgentConfig({ ...config, name: "😀".repeat(121) })!, /120/);
});
