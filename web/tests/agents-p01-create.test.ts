import assert from "node:assert/strict";
import { test } from "node:test";
import type { ModelInfo } from "../src/lib/responses/models.ts";
import { createCreationSession } from "../src/lib/agents/creation-session.ts";
import { checkUncertainCreation, createFromDraft, creationMessages, finishCreated, resolveModel } from "../src/lib/agents/create.ts";
import type { CreationFlow } from "../src/lib/agents/create.ts";
import p01 from "../src/lib/agents/scenes/p01.ts";
import { composeCreatePayload } from "../src/lib/agents/scenes/registry.ts";
import { WriteUnconfirmedError, outcomeOf } from "../src/lib/agents/write-outcome.ts";

// P01's Create flow without a browser: what is read, what is sent, and what a scope switch drops.
const model = (id: string, available = true) => ({ id, available, provider_accessible: true }) as ModelInfo;
const draft = () => ({
  "config.identity": { name: " Planner ", description: " Plans. ", label: "", iconColor: null },
  "config.parents": ["root"], "config.model": "",
  "resources.skills": ["skill"], "resources.artifacts": [], "resources.tools": [], "resources.knowledge-bases": ["kb"],
  "resources.guardrails": { useDefaults: true, ids: [] },
});
type Row = { id: string; name: string; description: string; createdAt: string };
const row = (id: string, name = "Planner", description = "Plans.") => ({ id, name, description, createdAt: "2026-11-14T00:00:00Z" });
function setup(options: { models?: () => Promise<ModelInfo[]>; knowledgeBases?: boolean; create?: () => Promise<string>; specialists?: () => Promise<Row[]>; shownDefaults?: string[] } = {}) {
  const session = createCreationSession();session.start(draft());
  const sent: Record<string, unknown>[] = [];
  let live = true;
  const flow: CreationFlow = {
    session, knowledgeBases: options.knowledgeBases ?? true, current: () => live, shownDefaults: options.shownDefaults ?? null,
    repository: {
      creationModels: options.models ?? (async () => [model("off", false), model("ready")]),
      creationGuardrails: async () => [{ id: "pii", label: "PII", description: "", available: true, tenantDefault: true }, { id: "safety", label: "Safety", description: "", available: true, tenantDefault: false }],
      creationSpecialists: options.specialists ?? (async () => []),
    },
    submit: () => session.submit({ create: async values => { sent.push(composeCreatePayload([p01], values) as never);return options.create ? options.create() : "new-id"; } }),
  };
  return { session, flow, sent, stop() { live = false; } };
}

test("Create reads models and tenant defaults, resolves Default and sends trimmed identity and complete snapshots", async () => {
  const { flow, sent } = setup();
  assert.deepEqual(await createFromDraft(flow), { kind: "created", id: "new-id" });
  assert.deepEqual(sent, [{ name: "Planner", description: "Plans.", parent_ids: ["root"], llm_config: { model: "ready" }, tool_ids: [], skill_ids: ["skill"], artifact_type_ids: [], knowledge_base_ids: ["kb"], guardrail_ids: ["pii"] }]);
});
test("a hidden Knowledge Bases section sends an explicit empty knowledge_base_ids", async () => {
  const { flow, sent } = setup({ knowledgeBases: false });
  await createFromDraft(flow);
  assert.deepEqual(sent[0].knowledge_base_ids, []);
});
test("a scope switch while Create waits for its reads drops the result and sends nothing", async () => {
  let release!: (value: ModelInfo[]) => void;
  const { flow, sent, stop, session } = setup({ models: () => new Promise(done => { release = done; }) });
  const pending = createFromDraft(flow);
  stop();session.cancel();release([model("ready")]);
  assert.deepEqual(await pending, { kind: "stale" });
  assert.equal(sent.length, 0);
});
test("no executable model blocks before any request", async () => {
  const { flow, sent } = setup({ models: async () => [model("off", false)] });
  assert.deepEqual(await createFromDraft(flow), { kind: "blocked", message: creationMessages.noModel });
  assert.equal(sent.length, 0);assert.equal(resolveModel("", []), null);
});
test("an uncertain create counts only agents that appeared since the request, with the sent name and description", async () => {
  const lost = () => Promise.reject(new WriteUnconfirmedError("lost"));
  // The same name and description already existed elsewhere before the request: not created.
  let reads = 0;
  const existing = setup({ create: lost, specialists: async () => { reads++;return [row("other-scope")]; } });
  assert.equal((await createFromDraft(existing.flow)).kind, "uncertain");
  assert.deepEqual(await checkUncertainCreation(existing.flow), { kind: "absent", message: creationMessages.absent });
  assert.equal(existing.session.snapshot().phase, "idle");assert.equal(reads, 2, "read before the request and when checking");

  // Exactly one new match is still only a candidate (someone else may have made it); confirming it
  // opens it without a second create.
  let after = false;
  const found = setup({ create: () => { after = true;return lost(); }, specialists: async () => after ? [row("other-scope"), row("new-id"), row("unrelated", "Other")] : [row("other-scope")] });
  await createFromDraft(found.flow);
  const one = await checkUncertainCreation(found.flow);
  assert.equal(one.kind, "ambiguous");assert.deepEqual(one.kind === "ambiguous" && [one.message, one.candidates.map(item => item.id)], [creationMessages.oneCandidate, ["new-id"]]);
  assert.equal(found.session.snapshot().phase, "uncertain");
  assert.deepEqual(await checkUncertainCreation(found.flow, "new-id"), { kind: "created", id: "new-id" });
  assert.equal(found.sent.length, 1);

  // Several new matches: the user decides, and nothing closes until then.
  after = false;
  const several = setup({ create: () => { after = true;return lost(); }, specialists: async () => after ? [row("a"), row("b")] : [] });
  await createFromDraft(several.flow);
  const result = await checkUncertainCreation(several.flow);
  assert.equal(result.kind, "ambiguous");assert.deepEqual(result.kind === "ambiguous" && result.candidates.map(item => item.id), ["a", "b"]);
  assert.equal(several.session.snapshot().phase, "uncertain");
  assert.deepEqual(await checkUncertainCreation(several.flow, "b"), { kind: "created", id: "b" });

  // No list from before the request: any match is only a candidate.
  let first = true;
  const unknown = setup({ create: lost, specialists: async () => { if (first) { first = false;throw new Error("offline"); }return [row("maybe")]; } });
  await createFromDraft(unknown.flow);
  assert.equal((await checkUncertainCreation(unknown.flow)).kind, "ambiguous");
  assert.deepEqual(await checkUncertainCreation(unknown.flow, null), { kind: "absent", message: creationMessages.absent });
});
test("Create stops when the tenant defaults changed since they were shown", async () => {
  const { flow, sent } = setup({ shownDefaults: ["safety"] });
  assert.deepEqual(await createFromDraft(flow), { kind: "blocked", message: creationMessages.defaultsChanged, refresh: "guardrails" });
  assert.equal(sent.length, 0);
});
test("a failed list refresh after Create keeps the created row and still opens it", async () => {
  const { session } = setup();
  await outcomeOf(async () => session.submit({ create: async () => "new-id" }));
  const calls: string[] = [];
  const result = await finishCreated(session, "new-id", { refreshCatalog: async () => false, retainCreated: async id => { calls.push(`retain ${id}`); }, open: id => calls.push(`open ${id}`) });
  assert.deepEqual(result, { listRefreshed: false });assert.deepEqual(calls, ["retain new-id", "open new-id"]);
  assert.equal(session.snapshot().open, false);
});
