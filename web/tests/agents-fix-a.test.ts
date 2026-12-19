import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import type { FixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsContext } from "../src/lib/agents/sdk-context.ts";
import type { Handle } from "../src/lib/agents/sdk-context.ts";
import { ConfigFieldError, modelMessages } from "../src/lib/agents/config.ts";
import { conflictFound, domainSlices, saveEndsEdit } from "../src/lib/agents/aggregate-save.ts";
import { InstructionsSaveError } from "../src/lib/agents/instructions.ts";
import { leaveDecision } from "../src/lib/agents/scenes/p08.ts";
import { SaveRefusedError, checkSave } from "../src/lib/agents/scenes/registry.ts";
import { agentScenes } from "../src/lib/agents/scenes/index.ts";
import { workspaceAccessDenied } from "../src/lib/workspace-scope.ts";

// Fix A: the saved agent's edit session, the aggregate Save and the host page. Framework-free parts.

const source = (path: string) => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");
const model = (id: string, efforts: string[] | null) => ({ id, name: id, available: true, provider_accessible: true, supported_reasoning_efforts: efforts, capabilities: { supported_sampling_parameters: [] } });
const repository = (models: unknown[] | Error) => ({ configModels: async () => { if (models instanceof Error) throw models;return models; } }) as never;
const slices = (draft: { model: string; reasoning: string }, saved: { model: string; reasoning: string }, name = "billing") => {
  const rest = { "config.sampling.temperature": "", "config.sampling.maxTokens": "", "config.sampling.topP": "", "config.sampling.frequencyPenalty": "", "config.sampling.presencePenalty": "", "config.style": { voice: "default", style: "default" }, "config.memory": { savedMemories: false, pastConversations: false }, "config.approval": false };
  return { drafts: { "config.model": draft, "config.identity": { name, icon: "" }, ...rest }, baselines: { "config.model": saved, "config.identity": { name: "billing", icon: "" }, ...rest } };
};
const check = (input: ReturnType<typeof slices>, dirty: string[], models: unknown[] | Error = [model("plain", null), model("ready", ["low", "high"])]) =>
  checkSave(agentScenes, { agentId: "a", specialist: true, repository: repository(models), ...input, dirtySlices: dirty } as never, ["builder", "instructions", "config"]);

test("P02's pre-save check refuses an effort the model lacks, a model that cannot run and a blank specialist name before any domain is sent", async () => {
  // An effort on a model with no effort settings: refused, naming the control.
  const effort = await check(slices({ model: "plain", reasoning: "high" }, { model: "plain", reasoning: "" }), ["config.model"]);
  assert.ok(effort instanceof SaveRefusedError);assert.ok(effort.cause instanceof ConfigFieldError);
  assert.equal(effort.reason, modelMessages.unsupportedEffort);assert.equal(effort.target?.label, "Reasoning effort");assert.equal(effort.section, "config");
  // A model change that leaves the saved effort unsupported is the same refusal.
  const switched = await check(slices({ model: "plain", reasoning: "high" }, { model: "ready", reasoning: "high" }), ["config.model"]);
  assert.equal(switched?.reason, modelMessages.unsupportedEffort);
  // A supported pairing, Default, and an untouched model slice all pass; the last without reading the models.
  assert.equal(await check(slices({ model: "ready", reasoning: "high" }, { model: "ready", reasoning: "" }), ["config.model"]), null);
  assert.equal(await check(slices({ model: "plain", reasoning: "" }, { model: "plain", reasoning: "high" }), ["config.model"]), null);
  assert.equal(await check(slices({ model: "plain", reasoning: "high" }, { model: "plain", reasoning: "high" }), ["config.style"], new Error("not read")), null);
  // A model that is not in the catalogue, and a catalogue that cannot be read.
  assert.equal((await check(slices({ model: "gone", reasoning: "" }, { model: "ready", reasoning: "" }), ["config.model"]))?.reason, modelMessages.unavailable);
  const unread = await check(slices({ model: "ready", reasoning: "low" }, { model: "ready", reasoning: "" }), ["config.model"], new Error("503"));
  assert.equal(unread?.reason, modelMessages.modelsFailed);assert.equal(unread?.target?.label, "Model");
  // A blank specialist name.
  const blank = await check(slices({ model: "ready", reasoning: "" }, { model: "ready", reasoning: "" }, "  "), ["config.identity"]);
  assert.equal(blank?.reason, modelMessages.specialistName);assert.equal(blank?.target?.label, "Specialist name");
});

test("agent updates use one stable ID and preserve cached configuration after a definite rejection", async () => {
  const context = createSdkAgentsContext({ client: {} as FixtureSession, providerId: "standalone", scope: null });
  const calls: string[] = [];
  const writer = (status?: number) => ({
    sdk: { agents: { update: async (id: string) => {
      calls.push(id);
      if (status) throw Object.assign(new Error(String(status)), { status_code: status });
    } } } as unknown as Parameters<typeof context.update>[0]["sdk"],
    request: () => { throw new Error("An agent metadata update must not change resource assignments."); },
  });
  const value: Handle = { id: "spec", root: "old-parent", sub: true, row: {} as never, config: {} as never };
  await assert.rejects(context.update(writer(404), value, {description:"changed"}), { status_code: 404 });
  assert.deepEqual(calls,["spec"]);assert.deepEqual(value.config,{});
  calls.length=0;
  await context.update(writer(),value,{description:"changed"});
  assert.deepEqual(calls,["spec"]);
  calls.length=0;await context.update(writer(),value,{});assert.deepEqual(calls,[]);
});

test("the Manage assignments dialog and its state are gone from the host page", () => {
  const page = source("src/components/agents/AgentsWorkspace.vue"), workspace = source("src/composables/useAgentsWorkspace.ts");
  for (const dead of ["assignmentOpen", "commitAssignments", "Save assignments", "assignments-dialog", "@manage"]) assert.equal(page.includes(dead), false, dead);
  assert.equal(workspace.includes("saveResources"), false);
});

test("the host composable reaches no Acorn element by a selector", () => {
  // Focus and scrolling go through refs the page hands over (Fix A, item 14).
  const workspace = source("src/composables/useAgentsWorkspace.ts");
  for (const query of ["querySelector", "closest(", "acorn-"]) assert.equal(workspace.includes(query), false, query);
});

test("copy the host owns", () => {
  assert.equal(workspaceAccessDenied, "You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.");
  assert.deepEqual(Object.keys(domainSlices), ["builder", "instructions"]);
});

test("only a fully saved header Save with nothing held for this Edit ends Edit", () => {
  assert.equal(saveEndsEdit({ from: "header", unsaved: false, heldForEdit: false }), true);
  // A leave guard still holding work for this Edit (it blocks "done") keeps Edit open after a confirmed Save.
  assert.equal(saveEndsEdit({ from: "header", unsaved: false, heldForEdit: true }), false);
  assert.equal(saveEndsEdit({ from: "header", unsaved: true, heldForEdit: false }), false);
  // A section Save stays in Edit (save-tab); the leave dialog's Save goes on to its destination.
  for (const from of ["section", "dialog"] as const) assert.equal(saveEndsEdit({ from, unsaved: false, heldForEdit: false }), false);
  assert.match(source("src/composables/useAgentsWorkspace.ts"), /saveEndsEdit\(\{ from, unsaved: dirty\.value, heldForEdit: guardsBlocking\(\{ kind: "done" \}\)\.length > 0 \}\)/);
});

test("a conflict is recognised from the step's own error and from a pre-save refusal, and nothing else", () => {
  const conflict = new InstructionsSaveError({ kind: "conflict", reason: "changed" }), other = new InstructionsSaveError({ kind: "refused", reason: "no" });
  assert.equal(conflictFound(conflict), true);
  // P09's check refused the whole Save: the typed error is the refusal's cause.
  assert.equal(conflictFound(new SaveRefusedError({ reason: "changed", section: "instructions", scene: "P09" }, { cause: conflict })), true);
  assert.equal(conflictFound(new SaveRefusedError({ reason: "no", section: "instructions", scene: "P09" }, { cause: other })), false);
  assert.equal(conflictFound(new SaveRefusedError({ reason: "x", section: "config", scene: "P05" })), false);
  assert.equal(conflictFound(other), false);assert.equal(conflictFound(null), false);
});

test("the leave dialog says a guard's sentence once, however many guards give it", () => {
  const advice = "Billing may have been deleted, so these changes can’t be saved until that is checked. Discard them or keep editing.";
  const choice = leaveDecision({ guards: [{ label: "the delete", advice }, { label: "the delete", advice }], stuck: false, target: "leave", drafts: true });
  assert.equal(choice.advice, `${advice} Discarding will permanently remove your unsaved edits.`);assert.equal(choice.canSave, false);
});

test("the removed Manage dialog left no styles behind", () => {
  assert.equal(source("src/components/agents/agents.css").includes("agent-assignment"), false);
});
