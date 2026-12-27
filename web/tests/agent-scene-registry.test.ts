import assert from "node:assert/strict";
import { test } from "node:test";
import { agentCreatePath, parseAgentsRoute } from "../src/lib/agents.ts";
import { createEditSession } from "../src/lib/agents/edit-session.ts";
import type { AgentFields, FieldsRepository, SdkAgentConfig } from "../src/lib/agents/fields.ts";
import { agentScenes } from "../src/lib/agents/scenes/index.ts";
import { readFileSync, readdirSync } from "node:fs";
import { createCreationSession } from "../src/lib/agents/creation-session.ts";
import { aggregateSaveOrder, hydrateEditSession, saveEditSession, submitCreation } from "../src/lib/agents/scenes/operations.ts";
import { previewSlices } from "../src/lib/agents/scenes/registry.ts";
import { SaveRefusedError, checkSave, claimed, composeConfigForm, composeCreatePayload, composeCreateSetup, composePermissions, composeSaveSteps, defineAgentScene, hydrateSlices, resolveCreationValues, saveCheckInput, saveOwnershipConflicts } from "../src/lib/agents/scenes/registry.ts";
import type { AgentSceneDefinition, SceneSaveContribution } from "../src/lib/agents/scenes/registry.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmed } from "../src/lib/agents/write-outcome.ts";
import { analyzeCoverage } from "../scripts/agent-scenes.mjs";

// Scenes type their slices by declaration merging in the app; these tests use loose records.
type Loose = Record<string, unknown>;
const saved = { verbosity: "high", available: false, llm_config: { model: "m" }, prompt_chips: [] } as unknown as SdkAgentConfig;
function repository(result: () => Promise<SdkAgentConfig>) {
  const writes: AgentFields[] = [];
  const fake: FieldsRepository = { readAgentConfig: async () => saved, cachedAgentConfig: () => saved, updateAgentFields: async (_id, fields) => { writes.push(fields);return result(); } };
  return { fake, writes };
}
const style = defineAgentScene({ id: "P02", hydrate: config => ({ "config.style": { verbosity: config.verbosity } }) as never,
  save: [{ domain: "config", kind: "fields", fields: ({ drafts, baselines }) => { const draft = (drafts as Loose)["config.style"] as { verbosity: string }, base = (baselines as Loose)["config.style"] as { verbosity: string };return draft.verbosity === base.verbosity ? {} : { verbosity: draft.verbosity as "low", llm_config: { model: "m2" } }; } }] });
const approval = defineAgentScene({ id: "P04", hydrate: config => ({ "config.availability": { enabled: config.available } }) as never,
  save: [{ domain: "config", kind: "fields", fields: ({ drafts, baselines }) => { const draft = (drafts as Loose)["config.availability"] as { enabled: boolean }, base = (baselines as Loose)["config.availability"] as { enabled: boolean };return draft.enabled === base.enabled ? {} : { available: draft.enabled, llm_config: { temperature: 0.1 } }; } }] });
const text = defineAgentScene({ id: "P09", save: [{ domain: "instructions", kind: "step", run: async ({ drafts }) => confirmed({ instructions: (drafts as Loose).instructions } as never) }] });
const order = ["builder", "instructions", "config"];

test("the registry lists all sixteen scenes once and nothing is claimed before a scene is built", () => {
  assert.deepEqual(agentScenes.map(scene => scene.id), ["P01", "P02", "P03", "P05", "P06", "P07", "P08", "P09", "P10", "P11", "P12", "P13", "P14", "P15", "P16", "P17"]);
  assert.equal(claimed(agentScenes, "list-header-actions"), false);
  assert.equal(claimed([defineAgentScene({ id: "P01", claims: ["list-header-actions"] })], "list-header-actions"), true);
  // P01 permits creation at tenant scope; P07 adds scope setup and permits it at a resolved product or child scope.
  assert.deepEqual(composePermissions(agentScenes, null, { create: false, availability: false }), { create: true, availability: false });
  const scoped = (resolved: boolean) => ({ provider_id: "p", scope: { provider: "p", scope_type: "product", scope_id: "x" }, path: [{ provider: "p", scope_type: "product", scope_id: "x" }], segments: [], resolved }) as never;
  assert.deepEqual(composePermissions(agentScenes, scoped(true), { create: false, availability: true }), { create: true, availability: true });
  assert.deepEqual(composePermissions(agentScenes, scoped(false), { create: false, availability: true }), { create: false, availability: true });
  // Wave 2 scenes contribute to the one Config save; P09 owns the Instructions save; P10 owns the builder save, which runs first.
  assert.deepEqual(composeSaveSteps(agentScenes, { agentId: "a", specialist: true, repository: repository(async () => saved).fake }, order).map(step => step.domain), ["builder", "instructions", "config"]);
});
test("parallel scenes contribute to one Config write and each gets its confirmed slices back", async () => {
  const scenes = [style, approval, text], { fake, writes } = repository(async () => ({ ...saved, verbosity: "low", available: true }) as SdkAgentConfig);
  const session = createEditSession<Loose>("agent-1");
  for (const [slice, value] of Object.entries(hydrateSlices(scenes, saved, { id: "agent-1", specialist: true }))) session.hydrate(slice, value, session.beginRead());
  session.hydrate("instructions", "Saved text", session.beginRead());session.startEditing();
  session.change("config.style", { verbosity: "low" });session.change("config.availability", { enabled: true });session.change("instructions", "Draft text");
  const steps = composeSaveSteps(scenes, { agentId: "agent-1", specialist: true, repository: fake }, order);
  assert.deepEqual(steps.map(step => step.domain), ["instructions", "config"], "steps follow the aggregate order");
  assert.deepEqual(await session.save(steps as never), { status: "confirmed", value: ["instructions", "config"] });
  assert.deepEqual(writes, [{ verbosity: "low", available: true, llm_config: { model: "m2", temperature: 0.1 } }], "one PATCH carries both scenes' fields, with nested settings merged");
  assert.equal(session.snapshot().dirty, false);assert.deepEqual(session.snapshot().slices["config.availability"]?.baseline, { enabled: true });assert.equal(session.draft("instructions"), "Draft text");
});
test("a Config write that is accepted but unconfirmed, or that two scenes both claim, is reported", async () => {
  const lost = repository(async () => { throw new WriteUnconfirmedError(); });
  const [step] = composeSaveSteps([style], { agentId: "a", specialist: true, repository: lost.fake }, order);
  assert.equal((await step.run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never)).status, "unconfirmed");
  const unchanged = await step.run({ "config.style": { verbosity: "high" } } as never, { "config.style": { verbosity: "high" } } as never);
  assert.equal(unchanged.status, "rejected");assert.equal(lost.writes.length, 1, "no request is sent when no scene produced a field");
  const clash = defineAgentScene({ id: "P03", save: [{ domain: "config", kind: "fields", fields: () => ({ verbosity: "medium" }) }] });
  const [both] = composeSaveSteps([style, clash], { agentId: "a", specialist: true, repository: lost.fake }, order);
  const outcome = await both.run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never);
  assert.equal(outcome.status === "rejected" && /P02 and P03 both set verbosity/.test(String((outcome.error as Error).message)), true);assert.equal(lost.writes.length, 1);
  const inner = defineAgentScene({ id: "P03", save: [{ domain: "config", kind: "fields", fields: () => ({ llm_config: { model: "other" } }) }] });
  const [nested] = composeSaveSteps([style, inner], { agentId: "a", specialist: true, repository: lost.fake }, order);
  const nestedOutcome = await nested.run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never);
  assert.equal(nestedOutcome.status === "rejected" && /P02 and P03 both set llm_config\.model/.test(String((nestedOutcome.error as Error).message)), true, "the same nested key from two scenes is a conflict");assert.equal(lost.writes.length, 1);
  // Two owners for one domain block that domain only; every other domain still saves.
  const doubled = composeSaveSteps([text, { ...text, id: "P10" }, style], { agentId: "a", specialist: true, repository: repository(async () => ({ ...saved, verbosity: "low" }) as SdkAgentConfig).fake }, order);
  assert.deepEqual(doubled.map(step => step.domain), ["instructions", "config"]);
  const blocked = await doubled[0].run({ instructions: "x" } as never, {} as never);
  assert.equal(blocked.status === "rejected" && /more than one owner: P09, P10/.test(String((blocked.error as Error).message)), true);
  assert.equal((await doubled[1].run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never)).status, "confirmed");
  assert.deepEqual(saveOwnershipConflicts([text, { ...text, id: "P10" }, style]), ["The instructions save has more than one owner: P09, P10."]);
  assert.ok(doubled[0].blocked instanceof Error, "the conflicting domain is marked blocked so the session saves the others first");
  assert.deepEqual(saveOwnershipConflicts(agentScenes), [], "the committed registry has one owner per save domain");
  // A contributor that names its slices is not asked for fields while one of them is not loaded.
  const needy = defineAgentScene({ id: "P05", save: [{ domain: "config", kind: "fields", slices: ["config.chips"], fields: ({ drafts }) => ({ prompt_chips: (drafts as Loose)["config.chips"] as never }) }] });
  const patient = repository(async () => ({ ...saved, verbosity: "low" }) as SdkAgentConfig);
  const [together] = composeSaveSteps([style, needy], { agentId: "a", specialist: true, repository: patient.fake }, order);
  await together.run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never);
  assert.deepEqual(patient.writes, [{ verbosity: "low", llm_config: { model: "m2" } }]);
  await together.run({ "config.style": { verbosity: "low" }, "config.chips": [] } as never, { "config.style": { verbosity: "high" } } as never);
  assert.deepEqual(Object.keys(patient.writes[1]).sort(), ["llm_config", "prompt_chips", "verbosity"]);
  const duplicates: string[] = [];
  assert.deepEqual(hydrateSlices([style, { ...style, id: "P05" }], saved, { id: "a", specialist: true }, (scene, error) => duplicates.push(`${scene}: ${(error as Error).message}`)), { "config.style": { verbosity: "high" } }, "the first scene keeps the slice");
  assert.deepEqual(duplicates, ["P05: More than one scene hydrates the config.style slice."]);
});
test("the create request is merged from every scene and refuses to go out incomplete", () => {
  const identity = defineAgentScene({ id: "P01", createPayload: values => ({ name: String((values as Loose).name), description: "d", tool_ids: [], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], llm_config: { model: "m" } }) });
  const format = defineAgentScene({ id: "P03", createPayload: () => ({ llm_config: { response_format: { type: "json_object" } } }) });
  const instructions = defineAgentScene({ id: "P06", createPayload: () => ({ prompt_block_ids: ["instructions"], block_mutations: [{ action: "create", block_id: "instructions", block_type: "static", body: "x", description: "", message: "system", mode: "cached", scope: "conversation", tags: [] }] }) });
  const payload = composeCreatePayload([identity, format, instructions], { name: "new-agent" } as never);
  assert.equal(payload.name, "new-agent");assert.deepEqual(payload.llm_config, { model: "m", response_format: { type: "json_object" } });assert.equal(payload.block_mutations?.length, 1);
  const more = defineAgentScene({ id: "P11", createPayload: () => ({ block_mutations: [{ action: "create", block_id: "tone", block_type: "static", body: "y", description: "", message: "system", mode: "cached", scope: "conversation", tags: [] }] }) });
  assert.deepEqual(composeCreatePayload([identity, instructions, more], { name: "n" } as never).block_mutations?.map(item => item.block_id), ["instructions", "tone"], "block mutations from several scenes are appended in scene order");
  assert.throws(() => composeCreatePayload([format, instructions], {} as never), /missing name, description, knowledge_base_ids, guardrail_ids/);
  assert.throws(() => composeCreatePayload([identity, { ...identity, id: "P02" }], { name: "x" } as never), /P01 and P02 both set name/);
});
test("permissions and Config form contributions compose without a shared file", () => {
  const create = defineAgentScene({ id: "P01", permissions: ({ scope }) => ({ create: scope !== null }) });
  const viewer = defineAgentScene({ id: "P16", permissions: ({ base }) => ({ create: base.create && false }) });
  assert.deepEqual(composePermissions([create], {} as never, { create: false, availability: true }), { create: true, availability: true });
  assert.deepEqual(composePermissions([create, viewer], {} as never, { create: false, availability: true }), { create: false, availability: true }, "a later scene can narrow an earlier one");
  const form: AgentSceneDefinition = { id: "P04", configForm: context => context === "edit" ? { slices: ["config.availability"], groups: [{ key: "p04.approval", label: "Approval" }], fields: [{ key: "p04.enabled", group: "p04.approval", kind: "boolean", label: "Require approval" }],
    values: drafts => ({ "p04.enabled": (drafts["config.availability"] as { enabled: boolean }).enabled }), change: (values, drafts) => values["p04.enabled"] === (drafts["config.availability"] as { enabled: boolean }).enabled ? {} : { "config.availability": { enabled: values["p04.enabled"] } } } : null };
  const composed = composeConfigForm([form, style], "edit");
  assert.deepEqual(composed.fields.map(field => field.key), ["p04.enabled"]);assert.deepEqual(composed.groups.map(group => group.key), ["p04.approval"]);
  assert.deepEqual(composed.values({ "config.availability": { enabled: false } }), { "p04.enabled": false });
  assert.deepEqual(composed.change({ "p04.enabled": true }, { "config.availability": { enabled: false } }), { "config.availability": { enabled: true } });
  assert.deepEqual(composed.change({ "p04.enabled": false }, { "config.availability": { enabled: false } }), {});
  assert.deepEqual(composeConfigForm([form], "create").fields, []);
  assert.deepEqual(composeConfigForm([form], "edit", ["config.base"]).fields, [], "a contribution is left out until its slice is loaded");assert.equal(composeConfigForm([form], "edit", ["config.base", "config.availability"]).fields.length, 1);
  assert.throws(() => composeConfigForm([form, { ...form, id: "P05" }], "edit"), /More than one scene adds the Config form key/);
});
test("legacy create URLs resolve the Agents list and request its dialog", () => {
  assert.equal(agentCreatePath("tools", "?provider=x"), "/configuration/agents/new/tools?provider=x");
  for (const path of ["/configuration/agents/new", "/configuration/agents/new/instructions"]) {
    const route = parseAgentsRoute(path, "?provider=x&q=planner");
    assert.equal(route.kind, "list");
    assert.equal(route.pathname, "/configuration/agents");
    assert.equal(route.createRequested, true);
    assert.equal(route.agentId, null);
    assert.equal(route.query, "planner");
  }
  assert.equal(parseAgentsRoute("/configuration/agents").createRequested, undefined);
  for (const path of ["/configuration/agents/new/unknown", "/configuration/agents/new/config/extra", "/configuration/agents/newer"]) assert.equal(parseAgentsRoute(path).kind, "unknown");
});

// ---- coverage analysis -------------------------------------------------------------------------

const manifests = [{ scene: "P01", count: 2, behaviors: [{ id: "a.one" }, { id: "a.two" }] }, { scene: "P02", count: 1, behaviors: [{ id: "b.one" }] }];
const listed = (title: string, file: string, problem: string | null = null, line = 1) => ({ title, file: `agent-create-edit/${file}`, line, problem });
test("coverage counts only one runnable test per ID in its own scene's spec", () => {
  const complete = analyzeCoverage(manifests, [listed("sdk/a.one", "p01-x.spec.ts"), listed("sdk/a.two", "p01-x.spec.ts"), listed("sdk/b.one", "p02-y.spec.ts"), listed("foundation/p01 placeholder", "p01-x.spec.ts")]);
  assert.equal(complete.ok, true);
  const gaps = analyzeCoverage(manifests, [listed("sdk/a.one", "p01-x.spec.ts", "skipped"), listed("sdk/a.two", "p01-x.spec.ts", "empty"), listed("sdk/a.two", "p01-x.spec.ts", null, 9), listed("sdk/b.one", "p01-x.spec.ts"), listed("sdk/z.unknown", "p02-y.spec.ts")]);
  const [p01, p02] = gaps.scenes;
  assert.deepEqual(p01.missing, ["a.one"], "a skipped test does not cover its ID");assert.equal(p01.unusable.length, 2);assert.equal(p01.duplicate.length, 1);
  assert.equal(p01.foreign.length, 1, "another scene's ID in this spec is reported");assert.deepEqual(p02.missing, []);assert.equal(p02.misplaced.length, 1);assert.equal(p02.unregistered.length, 1);assert.equal(gaps.ok, false);
  const scoped = analyzeCoverage(manifests, [listed("sdk/b.one", "p01-x.spec.ts"), listed("sdk/z.unknown", "p01-x.spec.ts")], { only: "p01" } as never);
  assert.equal(scoped.scenes.length, 1);assert.equal(scoped.scenes[0].foreign.length, 1);assert.equal(scoped.scenes[0].unregistered.length, 1);assert.equal(scoped.ok, false);
  const sameFile = analyzeCoverage(manifests, [], { sameFileDuplicates: [{ title: "sdk/a.one", first: "p01-x.spec.ts:3", second: "p01-x.spec.ts:9" }] } as never);
  assert.equal(sameFile.scenes[0].duplicate.length, 1);assert.throws(() => analyzeCoverage(manifests, [], { only: "p99" } as never), /Unknown scene/);
});

// ---- the wired compositions ---------------------------------------------------------------------

test("scene definition files import nothing from Vue, components, composables or the repository", () => {
  const directory = new URL("../src/lib/agents/scenes/", import.meta.url);
  const files = readdirSync(directory).filter(name => /^p\d{2}\.ts$/.test(name));
  assert.equal(files.length, 16);
  for (const name of files) {
    const source = readFileSync(new URL(name, directory), "utf8");
    for (const [, typeOnly, specifier] of source.matchAll(/^\s*import\s+(type\s+)?[^;]*?from\s+"([^"]+)";/gm)) {
      assert.ok(!/(^|\/)vue$|\.vue$|\/components\/|\/composables\//.test(specifier), `${name} imports ${specifier}: scene definitions are loaded by Node tests and the repository`);
      if (!typeOnly) assert.ok(!/repository\.ts$/.test(specifier), `${name} imports a value from ${specifier}, which would be a cycle`);
    }
    assert.ok(!/\bimport\s*\(/.test(source), `${name} uses a dynamic import`);
  }
});
test("after a detail read every scene's slices reach the edit session, and Save runs the registered contributions", async () => {
  const scenes = [style, approval, text], { fake, writes } = repository(async () => ({ ...saved, verbosity: "low" }) as SdkAgentConfig);
  const session = createEditSession<Loose>("agent-1");
  hydrateEditSession(session as never, scenes, saved, { id: "agent-1", specialist: true }, session.beginRead());
  assert.deepEqual(session.snapshot().slices["config.style"]?.baseline, { verbosity: "high" });assert.deepEqual(session.snapshot().slices["config.availability"]?.baseline, { enabled: false });
  session.hydrate("instructions", "Saved", session.beginRead());session.hydrate("resources.tools", ["a"], session.beginRead());session.startEditing();
  assert.deepEqual(await saveEditSession(session as never, scenes, { specialist: true, repository: fake }), { status: "confirmed", value: [] }, "a clean session saves nothing");assert.equal(writes.length, 0);
  session.change("config.style", { verbosity: "low" });session.change("instructions", "Draft");
  assert.deepEqual(await saveEditSession(session as never, scenes, { specialist: true, repository: fake, only: ["config"] }), { status: "confirmed", value: ["config"] });
  assert.deepEqual(session.snapshot().dirtyDomains, ["instructions"], "a single-section Save leaves the other section dirty");
  session.change("resources.tools", []);
  const outcome = await saveEditSession(session as never, scenes, { specialist: true, repository: fake });
  assert.equal(outcome.status, "partial", "a dirty domain no scene saves is reported");
  if (outcome.status === "partial") { assert.deepEqual(outcome.completed, ["instructions"]);assert.equal(outcome.failed, "resources"); }
  assert.deepEqual([...aggregateSaveOrder], ["builder", "instructions", "config"]);
});
test("Create merges every scene's payload and setup, and a composition error sends nothing", async () => {
  const identity = defineAgentScene({ id: "P01", createPayload: values => ({ name: String((values as Loose).name ?? ""), description: "d", tool_ids: [], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [] }) });
  const scope = defineAgentScene({ id: "P07", createSetup: (id, input) => [{ id: "p07.enable-scope", run: async () => { ran.push(`${id}:${String((input.values as Loose).name)}`); } }] });
  const ran: string[] = [], sent: unknown[] = [];
  const api = { createSpecialist: async (payload: unknown) => { sent.push(payload);return { id: "new-id" }; } };
  const session = createCreationSession<Loose>();session.start({ name: "new-agent" });
  assert.deepEqual(await submitCreation(session as never, [identity, scope], { scope: null, repository: api }), { status: "confirmed", value: "new-id" });
  assert.equal((sent[0] as { name: string }).name, "new-agent");assert.deepEqual(ran, ["new-id:new-agent"]);
  const incomplete = createCreationSession<Loose>();incomplete.start({ name: "x" });sent.length = 0;
  const outcome = await submitCreation(incomplete as never, [scope], { scope: null, repository: api });
  assert.equal(outcome.status, "rejected");assert.match(String(((outcome.status === "rejected" && outcome.error) as Error).message), /missing name, description/);
  assert.equal(sent.length, 0, "no request left");assert.equal(incomplete.snapshot().phase, "idle");assert.equal(incomplete.value("name"), "x");assert.equal(incomplete.cancel(), true);
  assert.throws(() => composeCreateSetup([scope, { ...scope, id: "P16" }], "id", { values: {}, scope: null }), /More than one scene adds the setup step p07.enable-scope/);
});

// ---- third review round ------------------------------------------------------------------------

test("a scene's own step replaces the foundation's default owner, and an accepting owner sends contributed fields itself", async () => {
  const seen: unknown[] = [];
  const base = defineAgentScene({ id: "F00", save: [{ domain: "config", kind: "step", default: true, acceptsFields: true, run: async ({ fields, equivalent }) => { seen.push(["F00", fields, equivalent("description", " a ", "a")]);return confirmed({}); } }, { domain: "instructions", kind: "step", default: true, run: async () => { seen.push(["F00 text"]);return confirmed({}); } }] });
  const input = { agentId: "a", specialist: true, repository: repository(async () => saved).fake };
  const withFields = composeSaveSteps([base, style], input, order);
  await withFields.find(step => step.domain === "config")!.run({ "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never);
  assert.deepEqual(seen, [["F00", { verbosity: "low", llm_config: { model: "m2" } }, undefined]], "the default owner receives the merged fields for its single request");
  seen.length = 0;
  const replaced = composeSaveSteps([base, text], input, order);
  await replaced.find(step => step.domain === "instructions")!.run({ instructions: "x" } as never, {} as never);
  assert.deepEqual(seen, [], "the scene's step ran instead of the default");assert.deepEqual(saveOwnershipConflicts([base, text, style]), []);
  const closed = defineAgentScene({ id: "P02", save: [{ domain: "config", kind: "step", run: async () => confirmed({}) }] });
  assert.deepEqual(saveOwnershipConflicts([base, closed, approval]), ["The config save has more than one owner: P02, P04."], "an owner that does not accept fields cannot be combined with field contributors");
  const precise = defineAgentScene({ id: "P05", save: [{ domain: "config", kind: "fields", fields: () => ({ max_turns: 3 }), equivalent: (field, sent, stored) => field === "description" ? String(sent).trim().toLowerCase() === String(stored).toLowerCase() : undefined }] });
  await composeSaveSteps([base, precise], input, order).find(step => step.domain === "config")!.run({} as never, {} as never);
  assert.deepEqual(seen.at(-1), ["F00", { max_turns: 3 }, true], "a scene's equivalence rule reaches the owner");
});

// ---- fourth review round -----------------------------------------------------------------------

test("a contribution missing one of its slices sends nothing of its own and its change is never confirmed", async () => {
  const pair = defineAgentScene({ id: "P05", hydrate: config => ({ "config.a": { on: config.available } }) as never,
    save: [{ domain: "config", kind: "fields", slices: ["config.a", "config.b"], fields: ({ drafts }) => ({ available: ((drafts as Loose)["config.a"] as { on: boolean }).on && ((drafts as Loose)["config.b"] as { ok: boolean }).ok }) }] });
  const scenes = [style, pair], { fake, writes } = repository(async () => ({ ...saved, verbosity: "low" }) as SdkAgentConfig);
  const session = createEditSession<Loose>("agent-1");
  hydrateEditSession(session as never, scenes, saved, { id: "agent-1", specialist: true }, session.beginRead());session.startEditing();
  session.change("config.a", { on: true });
  const alone = await saveEditSession(session as never, scenes, { specialist: true, repository: fake });
  assert.equal(alone.status, "rejected");assert.equal(writes.length, 0, "nothing was sent");assert.deepEqual(session.draft("config.a"), { on: true });assert.equal(session.isDirty("config"), true);
  session.change("config.style", { verbosity: "low" });
  const mixed = await saveEditSession(session as never, scenes, { specialist: true, repository: fake });
  assert.deepEqual(writes, [{ verbosity: "low", llm_config: { model: "m2" } }], "the other scene's change is still sent");
  assert.equal(mixed.status, "partial", "something was saved, so this is not a refusal");
  assert.deepEqual(mixed.status === "partial" && mixed.within, { domain: "config", saved: ["config.style"], unsaved: ["config.a"], reason: "unsent" });
  assert.deepEqual(session.snapshot().slices["config.style"]?.baseline, { verbosity: "low" });assert.deepEqual(session.draft("config.a"), { on: true }, "the unsent draft is not replaced by the saved value");
  assert.deepEqual(session.snapshot().slices["config.a"]?.baseline, { on: false });assert.deepEqual(session.snapshot().dirtyDomains, ["config"]);
  // The same holds when a domain owner sends the request: it is told which slices were not sent.
  let told: readonly string[] = [];
  const owner = defineAgentScene({ id: "F00", save: [{ domain: "config", kind: "step", default: true, acceptsFields: true, run: async ({ unsentSlices }) => { told = unsentSlices;return confirmed({ "config.a": { on: false }, "config.style": { verbosity: "low" } } as never); } }] });
  const [step] = composeSaveSteps([owner, ...scenes], { agentId: "a", specialist: true, repository: fake }, order);
  assert.deepEqual(await step.run({ "config.a": { on: true }, "config.style": { verbosity: "low" } } as never, { "config.style": { verbosity: "high" } } as never), { status: "confirmed", value: { "config.style": { verbosity: "low" } } });
  assert.deepEqual([...told].sort(), ["config.a", "config.b"]);
});
test("a scene whose hydrate throws loses only its own slices", () => {
  const broken = defineAgentScene({ id: "P03", hydrate: () => { throw new Error("unexpected schema"); } });
  const problems: string[] = [];
  const slices = hydrateSlices([style, broken, approval], saved, { id: "a", specialist: true }, (scene, error) => problems.push(`${scene}: ${(error as Error).message}`));
  assert.deepEqual(slices, { "config.style": { verbosity: "high" }, "config.availability": { enabled: false } });assert.deepEqual(problems, ["P03: unexpected schema"]);
  const session = createEditSession<Loose>("a");
  hydrateEditSession(session as never, [style, broken], saved, { id: "a", specialist: true }, session.beginRead(), () => {});
  assert.equal(session.snapshot().slices["config.style"]?.status, "ready");
});

// ---- fifth review round ------------------------------------------------------------------------

test("a scene that cannot read the confirming config after its fields were sent is confirmed from its draft, not reported unsent", async () => {
  let reads = 0;
  const fragile = defineAgentScene({ id: "P03", hydrate: config => { if (++reads > 1) throw new Error("schema changed");return { "config.format": { verbosity: config.verbosity } } as never; },
    save: [{ domain: "config", kind: "fields", slices: ["config.format"], fields: ({ drafts }) => ({ verbosity: ((drafts as Loose)["config.format"] as { verbosity: "low" }).verbosity }) }] });
  const { fake, writes } = repository(async () => ({ ...saved, verbosity: "low" }) as SdkAgentConfig), scenes = [fragile, approval];
  const session = createEditSession<Loose>("agent-1");
  hydrateEditSession(session as never, scenes, saved, { id: "agent-1", specialist: true }, session.beginRead());session.startEditing();
  session.change("config.format", { verbosity: "low" });
  const quiet = console.error;console.error = () => {};
  try {
    assert.deepEqual(await saveEditSession(session as never, scenes, { specialist: true, repository: fake }), { status: "confirmed", value: ["config"] });
  } finally { console.error = quiet; }
  assert.equal(writes.length, 1);assert.equal(session.snapshot().dirty, false, "the sent draft is the confirmed value, so nothing loops");
  assert.deepEqual(session.snapshot().slices["config.format"]?.baseline, { verbosity: "low" });assert.deepEqual(session.snapshot().slices["config.availability"]?.baseline, { enabled: false });
  assert.deepEqual(await saveEditSession(session as never, scenes, { specialist: true, repository: fake }), { status: "confirmed", value: [] });assert.equal(writes.length, 1);
});

// ---- sixth review round ------------------------------------------------------------------------

test("preview slices are isolated per scene and have one owner, like hydrate", () => {
  const one = defineAgentScene({ id: "P03", previewSlices: () => ({ "config.a": 1 }) as never });
  const broken = defineAgentScene({ id: "P04", previewSlices: () => { throw new Error("no preview data"); } });
  const clash = defineAgentScene({ id: "P05", previewSlices: () => ({ "config.a": 2, "config.b": 3 }) as never });
  const problems: string[] = [];
  assert.deepEqual(previewSlices([one, broken, clash], { id: "a" }, (scene, error) => problems.push(`${scene}: ${(error as Error).message}`)), { "config.a": 1, "config.b": 3 });
  assert.deepEqual(problems, ["P04: no preview data", "P05: More than one scene supplies the config.a preview slice."]);
});
test("nothing an owner resolves is adopted for a slice that was not sent, confirmed or observed", async () => {
  const pair = defineAgentScene({ id: "P05", save: [{ domain: "config", kind: "fields", slices: ["config.a", "config.b"], fields: () => ({ available: true }) }] });
  const owner = (result: "confirmed" | "unconfirmed" | "partial") => defineAgentScene({ id: "F00", save: [{ domain: "config", kind: "step", default: true, acceptsFields: true, run: async () => {
    const slices = { "config.a": { on: false }, "config.base": { name: "n" } } as never;
    return result === "confirmed" ? confirmed(slices) : result === "unconfirmed" ? { status: "unconfirmed", error: new Error("x"), observed: slices } : { status: "partial", completed: [], failed: "config", remaining: [], cause: "unconfirmed", error: new Error("x"), observed: slices };
  } }] });
  const input = { agentId: "a", specialist: true, repository: repository(async () => saved).fake };
  for (const result of ["confirmed", "unconfirmed", "partial"] as const) {
    const [step] = composeSaveSteps([owner(result), pair], input, order);
    const outcome = await step.run({ "config.a": { on: true }, "config.base": { name: "n" } } as never, {} as never);
    const kept = outcome.status === "confirmed" ? outcome.value : (outcome as { observed?: unknown }).observed;
    assert.deepEqual(kept, { "config.base": { name: "n" } }, `${result}: the unsent slice is left out`);
  }
});

/** A session with Instructions and Config both dirty, a text owner that records its writes, and a Config contributor with a check. */
function checkedSave(check: NonNullable<AgentSceneDefinition["save"]>[number]["check"]) {
  const order: string[] = [], { fake, writes } = repository(async () => ({ ...saved, available: true }) as SdkAgentConfig);
  const owner = defineAgentScene({ id: "P09", save: [{ domain: "instructions", kind: "step", run: async ({ drafts }) => { order.push("instructions");return confirmed({ instructions: (drafts as Loose).instructions } as never); } }] });
  const checked = defineAgentScene({ id: "P04", hydrate: approval.hydrate, save: [{ ...approval.save![0], slices: ["config.availability"], check } as SceneSaveContribution] });
  const scenes = [style, checked, owner], session = createEditSession<Loose>("agent-1");
  for (const [slice, value] of Object.entries(hydrateSlices(scenes, saved, { id: "agent-1", specialist: true }))) session.hydrate(slice, value, session.beginRead());
  session.hydrate("instructions", "Saved text", session.beginRead());session.startEditing();
  return { session, scenes, fake, writes, order };
}
test("a scene's pre-save check refuses the whole Save before any domain is sent, with a reason and its section", async () => {
  let checks = 0;
  const { session, scenes, fake, writes, order } = checkedSave(async ({ drafts, baselines, agentId, signal }) => {
    checks++;assert.equal(agentId, "agent-1");assert.equal(signal.aborted, false);
    assert.deepEqual((drafts as Loose)["config.availability"], { enabled: true });assert.deepEqual((baselines as Loose)["config.availability"], { enabled: false });
    return { reason: "Choose an available reviewer." };
  });
  // Only another contribution is dirty: this check does not run.
  const other = checkedSave(() => { checks++;return { reason: "never asked" }; });
  other.session.change("config.style", { verbosity: "low" });
  assert.equal((await saveEditSession(other.session as never, other.scenes, { specialist: true, repository: other.fake, only: ["config"] })).status, "confirmed");assert.equal(checks, 0);
  // Instructions and this contribution dirty: Save all is refused before Instructions is written.
  session.change("instructions", "New text");session.change("config.availability", { enabled: true });
  const sent = writes.length, outcome = await saveEditSession(session as never, scenes, { specialist: true, repository: fake });
  assert.equal(outcome.status, "rejected");assert.equal(checks, 1);assert.deepEqual(order, []);assert.equal(writes.length, sent);
  const error = outcome.status === "rejected" ? outcome.error : null;
  assert.ok(error instanceof SaveRefusedError && error instanceof WriteRejectedError);
  assert.deepEqual([error.reason, error.section, error.scene, error.message], ["Choose an available reviewer.", "config", "P04", "Choose an available reviewer."]);
  // It is the session's last outcome, every draft is kept, and nothing waits to be reconciled.
  const after = session.snapshot();
  assert.equal(after.lastOutcome, outcome);assert.deepEqual(after.dirtyDomains.sort(), ["config", "instructions"]);assert.deepEqual(after.unreconciledDomains, []);assert.equal(after.busy, false);
  // A section Save of another domain does not run it; a section Save of its own domain does.
  assert.equal((await saveEditSession(session as never, scenes, { specialist: true, repository: fake, only: ["instructions"] })).status, "confirmed");assert.deepEqual(order, ["instructions"]);assert.equal(checks, 1);
  assert.equal((await saveEditSession(session as never, scenes, { specialist: true, repository: fake, only: ["config"] })).status, "rejected");assert.equal(checks, 2);assert.equal(writes.length, sent);
});
test("a pre-save check that passes, throws or never answers", async () => {
  // Passing (sync or async, returning nothing): the Save runs as before.
  const passing = checkedSave(() => undefined);
  passing.session.change("instructions", "New text");passing.session.change("config.availability", { enabled: true });
  assert.equal((await saveEditSession(passing.session as never, passing.scenes, { specialist: true, repository: passing.fake })).status, "confirmed");
  assert.deepEqual(passing.order, ["instructions"]);assert.deepEqual(passing.writes, [{ available: true, llm_config: { temperature: 0.1 } }]);
  // A thrown WriteRejectedError gives its message as the reason and is kept as the cause; any other throw gets a generic reason.
  const cause = new WriteRejectedError("The reviewer isn’t available.");
  const throwing = checkedSave(() => { throw cause; });
  throwing.session.change("config.availability", { enabled: true });
  const thrown = await saveEditSession(throwing.session as never, throwing.scenes, { specialist: true, repository: throwing.fake });
  assert.ok(thrown.status === "rejected" && thrown.error instanceof SaveRefusedError && thrown.error.reason === "The reviewer isn’t available." && thrown.error.cause === cause);
  const broken = checkedSave(() => { throw new TypeError("x is undefined"); });
  broken.session.change("config.availability", { enabled: true });
  const failed = await saveEditSession(broken.session as never, broken.scenes, { specialist: true, repository: broken.fake });
  assert.ok(failed.status === "rejected" && failed.error instanceof SaveRefusedError && failed.error.reason === "A check before saving failed, so nothing was saved. Try again.");
  // One that never answers is aborted after the limit and refuses the Save; the session is not left busy.
  let aborted = false;
  const hung = checkedSave(({ signal }) => new Promise<void>(() => { signal.addEventListener("abort", () => { aborted = true; }); }));
  hung.session.change("instructions", "New text");hung.session.change("config.availability", { enabled: true });
  const late = await saveEditSession(hung.session as never, hung.scenes, { specialist: true, repository: hung.fake, checkTimeoutMs: 20 });
  assert.ok(late.status === "rejected" && late.error instanceof SaveRefusedError && /didn’t finish/.test(late.error.reason));
  assert.equal(aborted, true);assert.deepEqual(hung.order, []);assert.equal(hung.writes.length, 0);assert.equal(hung.session.snapshot().busy, false);
  // The agent changed while a check was running: nothing of that Save is sent to the new agent.
  let release!: () => void;
  const switching = checkedSave(() => new Promise<void>(done => { release = done; }));
  switching.session.change("config.availability", { enabled: true });
  const pending = saveEditSession(switching.session as never, switching.scenes, { specialist: true, repository: switching.fake });
  await new Promise(resolve => setTimeout(resolve, 5));
  switching.session.retarget("agent-2");release();
  assert.equal((await pending).status, "rejected");assert.equal(switching.writes.length, 0);
});
test("the session is busy while a pre-save check is pending (PR #27 re-check N1, N2)", async () => {
  const held = (answer: () => void | { reason: string } = () => undefined) => {
    let release!: () => void, checks = 0;
    const made = checkedSave(() => { checks++;return new Promise(done => { release = () => done(answer()); }); });
    made.session.change("instructions", "New text");made.session.change("config.availability", { enabled: true });
    const pending = saveEditSession(made.session as never, made.scenes, { specialist: true, repository: made.fake });
    return { ...made, pending, release: () => release(), checks: () => checks };
  };
  const tick = () => new Promise(resolve => setTimeout(resolve, 5));
  // A draft cannot change after it was checked: the change is refused, and what was checked is what is sent.
  const editing = held();await tick();
  assert.equal(editing.session.snapshot().busy, true);
  assert.throws(() => editing.session.change("config.availability", { enabled: true, reviewer: "unchecked" }), /save is in progress/);
  editing.release();
  assert.equal((await editing.pending).status, "confirmed");assert.deepEqual(editing.writes, [{ available: true, llm_config: { temperature: 0.1 } }]);
  // Edit cannot be left, even with discard, so a late refusal is still this Save's outcome and the drafts are kept.
  const leaving = held(() => ({ reason: "No reviewer." }));await tick();
  assert.equal(leaving.session.stopEditing({ discard: true }), false);
  leaving.release();
  const refused = await leaving.pending;
  assert.ok(refused.status === "rejected" && refused.error instanceof SaveRefusedError);
  assert.equal(leaving.session.snapshot().lastOutcome, refused);assert.equal(leaving.session.snapshot().dirty, true);assert.equal(leaving.session.snapshot().busy, false);
  assert.deepEqual(leaving.order, []);assert.equal(leaving.writes.length, 0);
  // Leaving for another agent and coming back is a different session generation: the old Save sends nothing.
  const returning = held();await tick();
  returning.session.retarget("agent-2");returning.session.retarget("agent-1");
  for (const [slice, value] of Object.entries(hydrateSlices(returning.scenes, saved, { id: "agent-1", specialist: true }))) returning.session.hydrate(slice, value, returning.session.beginRead());
  returning.session.hydrate("instructions", "Saved text", returning.session.beginRead());returning.session.startEditing();
  returning.session.change("config.availability", { enabled: true });
  returning.release();
  assert.equal((await returning.pending).status, "rejected");
  assert.deepEqual(returning.order, []);assert.equal(returning.writes.length, 0);
  assert.equal(returning.session.snapshot().lastOutcome, null);assert.equal(returning.session.snapshot().busy, false);assert.equal(returning.session.snapshot().dirty, true);
  // A second Save during the check returns an outcome, runs no second check and sends nothing of its own.
  const twice = held();await tick();
  const second = await saveEditSession(twice.session as never, twice.scenes, { specialist: true, repository: twice.fake });
  assert.ok(second.status === "rejected" && second.error instanceof WriteRejectedError && /already in progress/.test(second.error.message));
  assert.equal(twice.checks(), 1);assert.equal(twice.writes.length, 0);
  twice.release();
  assert.equal((await twice.pending).status, "confirmed");assert.equal(twice.checks(), 1);assert.equal(twice.writes.length, 1);assert.deepEqual(twice.order, ["instructions"]);
});
test("checkSave picks the checks of dirty contributions only, and a refusal can name another section", async () => {
  const calls: string[] = [];
  const scenes = [
    defineAgentScene({ id: "P05", save: [{ domain: "config", kind: "fields", slices: ["config.chips"], fields: () => ({}), check: () => { calls.push("P05");return { reason: "Fix a prompt.", section: "instructions", target: { label: "Prompts", section: "instructions", selector: "#prompts" } }; } }] }),
    defineAgentScene({ id: "P10", save: [{ domain: "builder", kind: "step", run: async () => confirmed({} as never), check: () => { calls.push("P10"); } }] }),
    defineAgentScene({ id: "P03", save: [{ domain: "config", kind: "fields", fields: () => ({}), check: () => { calls.push("P03"); } }] }),
  ];
  const input = { agentId: "a", repository: repository(async () => saved).fake, drafts: { "config.chips": [1], "config.format": 1, builder: 1 } as never, baselines: { "config.chips": [], "config.format": 1, builder: 0 } as never };
  assert.equal(await checkSave(scenes, { ...input, dirtySlices: [] }, ["builder", "config"]), null);assert.deepEqual(calls, []);
  // A contribution that names no slices is checked whenever its domain is dirty; a step likewise.
  assert.equal(await checkSave(scenes, { ...input, dirtySlices: ["config.format", "builder"] }, ["builder", "config"]), null);assert.deepEqual(calls, ["P10", "P03"]);
  const refusal = await checkSave(scenes, { ...input, dirtySlices: ["config.chips"] }, ["config"]);
  assert.deepEqual([refusal?.reason, refusal?.section, refusal?.scene], ["Fix a prompt.", "instructions", "P05"]);
  // A refusal can name the control to fix; the save alert offers "Go to <label>" from it.
  assert.deepEqual(refusal?.target, { label: "Prompts", section: "instructions", selector: "#prompts" });
  // A thrown error's own target is carried too; a refusal without one has none.
  const thrower = [defineAgentScene({ id: "P04", save: [{ domain: "config", kind: "fields", fields: () => ({}), check: () => { throw Object.assign(new WriteRejectedError("No."), { target: { label: "Approval", section: "config", selector: "#edit" } }); } }] })];
  assert.deepEqual((await checkSave(thrower, { ...input, dirtySlices: ["config.format"] }, ["config"]))?.target, { label: "Approval", section: "config", selector: "#edit" });
  const plain = [defineAgentScene({ id: "P04", save: [{ domain: "config", kind: "fields", fields: () => ({}), check: () => ({ reason: "No." }) }] })];
  assert.equal((await checkSave(plain, { ...input, dirtySlices: ["config.format"] }, ["config"]))?.target, undefined);
  // Not among the domains being saved: not checked.
  calls.length = 0;assert.equal(await checkSave(scenes, { ...input, dirtySlices: ["config.chips", "builder"] }, ["builder"]), null);assert.deepEqual(calls, ["P10"]);
  // A slice that is not loaded cannot be sent, so its check is skipped; the Save reports that itself.
  assert.equal(await checkSave(scenes, { ...input, drafts: {} as never, dirtySlices: ["config.chips"] }, ["config"]), null);
  assert.deepEqual(saveCheckInput({ a: { status: "ready", draft: 1, baseline: 1 }, b: { status: "ready", draft: [2], baseline: [1] }, c: { status: "loading" } }), { drafts: { a: 1, b: [2] }, baselines: { a: 1, b: [1] }, dirtySlices: ["b"] });
});
test("createResolve settles values before the one create request, is abortable, and a rejection sends nothing", async () => {
  const requests: unknown[] = [], api = { createSpecialist: async (payload: unknown) => { requests.push(payload);return { id: "new-id" }; } };
  const base = defineAgentScene({ id: "P01", createPayload: values => ({ name: String((values as Loose).name), description: "d", tool_ids: [], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], label: (values as Loose).reviewer as string }) });
  const resolving = (resolve: NonNullable<AgentSceneDefinition["createResolve"]>) => [base, defineAgentScene({ id: "P04", createResolve: resolve })];
  const open = () => { const session = createCreationSession<Loose>();session.start({ name: "n", reviewer: "" });return session; };
  // Resolved values reach createPayload; the session's own draft is not changed.
  const session = open();
  assert.deepEqual(await submitCreation(session as never, resolving(async ({ values, repository, signal }) => { assert.equal(repository, api);assert.equal(signal.aborted, false);assert.equal((values as Loose).reviewer, "");return { reviewer: "model-ready" } as never; }), { scope: null, repository: api }), { status: "confirmed", value: "new-id" });
  assert.equal((requests[0] as Loose).label, "model-ready");
  // A rejection is a retryable refusal with its reason, and nothing is posted.
  const refused = open(), reason = new WriteRejectedError("Choose an available reviewer.");
  const outcome = await submitCreation(refused as never, resolving(async () => { throw reason; }), { scope: null, repository: api });
  assert.ok(outcome.status === "rejected" && outcome.error === reason);assert.equal(requests.length, 1);
  assert.equal(refused.snapshot().phase, "idle");assert.equal(refused.snapshot().values.reviewer, "");
  // One that never answers is aborted after the limit.
  let aborted = false;
  const error = await resolveCreationValues(resolving(({ signal }) => new Promise(() => { signal.addEventListener("abort", () => { aborted = true; }); })), {} as never, api, { timeoutMs: 20 }).catch(error => error);
  assert.ok(error instanceof WriteRejectedError && /didn’t finish/.test(error.message));assert.equal(aborted, true);
  // Scenes without the hook: the values pass through untouched.
  const values = { name: "n" } as never;
  assert.equal(await resolveCreationValues([base], values, api), values);
});
