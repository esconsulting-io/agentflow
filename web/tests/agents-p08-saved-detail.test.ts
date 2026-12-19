// P08: a Config save sends only what the user changed from the values their form was given, even
// after another operation re-read the agent in the background (config.agents.edit.background-refresh).
import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";

function setup() {
  const api = sdkApiFixture();
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  return { api, repository: createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher }) };
}
const signal = () => new AbortController().signal;
const writes = (api: ReturnType<typeof sdkApiFixture>, since: number) => api.calls.slice(since).filter(call => call.method !== "GET");

test("a Config save after a background re-read does not send back fields the user left alone", async () => {
  const { api, repository } = setup();
  await repository.list(signal());
  const opened = await repository.detail(specialistId, signal());
  // Another writer changes the description and model; an assignment save then re-reads the agent's config.
  api.configs[specialistId].description = "Changed elsewhere";
  api.configs[specialistId].llm_config = { ...api.configs[specialistId].llm_config, model: "model-changed-elsewhere" };
  await repository.saveResources(specialistId, "tools", ["90000000-0000-4000-8000-000000000010"]);
  const since = api.calls.length;
  const saved = await repository.saveConfig(specialistId, { ...opened.config, verbosity: "Concise" });
  assert.deepEqual(writes(api, since).map(call => call.body), [{ verbosity: "low" }]);
  assert.equal(api.configs[specialistId].description, "Changed elsewhere");
  // The confirmed detail shows the other writer's values, and the next save starts from them.
  assert.equal(saved.config.description, "Changed elsewhere");assert.equal(saved.config.model, "model-changed-elsewhere");
  const again = api.calls.length;
  await repository.saveConfig(specialistId, { ...saved.config, description: "Mine now" });
  assert.deepEqual(writes(api, again).map(call => call.body), [{ description: "Mine now" }]);
});

test("a field the user did change is still sent after a background re-read", async () => {
  const { api, repository } = setup();
  await repository.list(signal());
  const opened = await repository.detail(specialistId, signal());
  api.configs[specialistId].description = "Changed elsewhere";
  await repository.saveResources(specialistId, "tools", ["90000000-0000-4000-8000-000000000010"]);
  const since = api.calls.length;
  await repository.saveConfig(specialistId, { ...opened.config, description: "The user's description" });
  assert.deepEqual(writes(api, since).map(call => call.body), [{ description: "The user's description" }]);
});

test("a save diffs against an adopted read: one baseline whatever the form starts from (review B1, B2)", async () => {
  const { api, repository } = setup();
  await repository.list(signal());
  const opened = await repository.detail(specialistId, signal());
  // Another writer changed the description and model; the workspace adopted that read into the form.
  api.configs[specialistId].description = "Changed elsewhere";
  api.configs[specialistId].llm_config = { ...api.configs[specialistId].llm_config, model: "model-changed-elsewhere" };
  const adopted = { ...opened.config, description: "Changed elsewhere", model: "model-changed-elsewhere" };
  repository.adoptFormBaseline(specialistId, adopted);
  assert.deepEqual(repository.formBaseline(specialistId), adopted);
  api.configs[specialistId].description = "Third writer";
  const since = api.calls.length;
  await repository.saveConfig(specialistId, { ...adopted, verbosity: "Concise" });
  assert.deepEqual(writes(api, since).map(call => call.body), [{ verbosity: "low" }]);
  assert.equal(api.configs[specialistId].description, "Third writer");
});

const discardConsequence = "Discarding will permanently remove your unsaved edits.";

test("the leave dialog offers Save only when saving can finish", async () => {
  const { leaveDecision } = await import("../src/lib/agents/scenes/p08.ts");
  const saving = { label: "the new agent", save: async () => true }, keepOnly = { label: "the new agent" };
  assert.deepEqual(leaveDecision({ guards: [], stuck: false, target: "navigate" }), { kind: "save", canSave: true, primary: "save", unsavable: [], title: "Unsaved changes", advice: `Save these edits before leaving. ${discardConsequence}`, unconfirmed: `Your last save couldn’t be confirmed. Save to check it. ${discardConsequence}` });
  assert.equal(leaveDecision({ guards: [saving], stuck: false, target: "done" }).advice, `Save these edits to finish editing. ${discardConsequence}`);
  assert.deepEqual(leaveDecision({ guards: [keepOnly], stuck: false, target: "navigate" }), { kind: "discard", canSave: false, primary: "discard", unsavable: ["the new agent"], title: "Unsaved changes", advice: `The new agent can’t be saved from here. ${discardConsequence}`, unconfirmed: `Your last save couldn’t be confirmed. ${discardConsequence}` });
  const stuck = leaveDecision({ guards: [], stuck: true, target: "leave" });
  assert.equal(stuck.primary, "discard");assert.doesNotMatch(stuck.advice, /Save/);assert.doesNotMatch(stuck.unconfirmed, /Save/);
  // A guard with an empty label does not throw, and is still named.
  assert.equal(leaveDecision({ guards: [{ label: "" }], stuck: false, target: "navigate" }).advice, `This work can’t be saved from here. ${discardConsequence}`);
  assert.match(leaveDecision({ guards: [], stuck: false, target: "navigate" }).unconfirmed, /Save to check it/);
});

test("an uncertain create is left for checking, never saved or discarded from the leave dialog", async () => {
  const { leaveDecision } = await import("../src/lib/agents/scenes/p08.ts");
  const uncertain = { label: "the new agent", save: async () => true, mode: () => "uncertain" as const };
  const choice = leaveDecision({ guards: [uncertain], stuck: false, target: "navigate" });
  assert.equal(choice.kind, "leave");assert.equal(choice.primary, "leave");assert.equal(choice.canSave, false);
  assert.equal(choice.title, "Leave without confirming?");
  assert.equal(choice.advice, "The new agent may already have been created. Leave and check later, or stay.");
  assert.doesNotMatch(`${choice.title} ${choice.advice}`, /save|discard/i);
  // The same guard once its outcome is known is an ordinary unsaved draft again.
  assert.equal(leaveDecision({ guards: [{ ...uncertain, mode: () => undefined }], stuck: false, target: "navigate" }).kind, "save");
  // With agent drafts or other unsaved work alongside, there is something to discard: Save stays off and nothing claims it can.
  for (const input of [{ guards: [uncertain], drafts: true }, { guards: [uncertain, { label: "a draft", save: async () => true }], drafts: false }]) {
    const mixed = leaveDecision({ ...input, stuck: false, target: "navigate" });
    assert.equal(mixed.kind, "discard");assert.equal(mixed.canSave, false);assert.match(mixed.advice, /can’t be saved from here/);
  }
});

test("a leave guard's own advice replaces the generated sentence, and guards without one read as before (P09, design review)", async () => {
  const { leaveDecision } = await import("../src/lib/agents/scenes/p08.ts");
  const advice = "The saved instructions changed after you started editing, so this draft can’t be saved from here. Discard or keep editing.";
  const advised = { label: "the instructions draft", advice }, plain = { label: "the new agent" };
  // Still a guard without `save`: Discard is the main action and Save is off; only the sentence is the guard's own.
  assert.deepEqual(leaveDecision({ guards: [advised], stuck: false, target: "navigate", drafts: true }), { kind: "discard", canSave: false, primary: "discard", unsavable: ["the instructions draft"], title: "Unsaved changes", advice: `${advice} ${discardConsequence}`, unconfirmed: `Your last save couldn’t be confirmed. ${discardConsequence}` });
  // With another guard that has none, the generated sentence names only that one.
  assert.equal(leaveDecision({ guards: [plain, advised], stuck: false, target: "leave" }).advice, `The new agent can’t be saved from here. ${advice} ${discardConsequence}`);
  assert.equal(leaveDecision({ guards: [plain], stuck: false, target: "leave" }).advice, `The new agent can’t be saved from here. ${discardConsequence}`);
  assert.equal(leaveDecision({ guards: [{ label: "the new agent", advice: "  " }], stuck: false, target: "leave" }).advice, `The new agent can’t be saved from here. ${discardConsequence}`);
  // A guard that can save keeps the ordinary question even if it carries advice.
  assert.equal(leaveDecision({ guards: [{ ...advised, save: async () => true }], stuck: false, target: "navigate" }).advice, `Save these edits before leaving. ${discardConsequence}`);
});
