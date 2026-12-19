import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { PROMPT_CHIP_ICONS } from "../src/lib/responses/prompts.ts";
import type { PromptChip } from "../src/lib/responses/prompts.ts";
import { blankChip, chipIcons, chipLimit, chipProblems, chipsReflected, invalidChipsMessage, moved, newAgentStartingPrompts, promptChipsValue, remaining, startingPromptsApplied, startingPromptsDraft, startingPromptsRefusal, startingPromptsIssues, startingPromptsValid, withChips, withDefaults, wireChips } from "../src/lib/agents/chips.ts";
import type { StartingPromptsDraft } from "../src/lib/agents/chips.ts";
import type { AgentFields } from "../src/lib/agents/fields.ts";
import p05 from "../src/lib/agents/scenes/p05.ts";
import { SaveRefusedError, checkSave } from "../src/lib/agents/scenes/registry.ts";
import { WriteRejectedError, WriteUnconfirmedError } from "../src/lib/agents/write-outcome.ts";
import { appIcons } from "../src/lib/icons.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { savedOverride, seedChips, wireChipIcons } from "./fixtures/sdk/chips.ts";
import { rootId, sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";

// P05 · Suggested starting prompts: the draft rules, what is sent, and the repository operations
// against the installed SDK with a synthetic Core boundary. Not connected verification.

const chip = (icon: PromptChip["icon"], label: string, prompt: string): PromptChip => ({ icon, label, prompt });
const defaults = [chip("calendar", "Plan my week", "Help me plan my week.")];
const custom = [chip("star_outline", "Top accounts", "List my top accounts."), chip("bolt", "Quick summary", "Summarize today.")];
const saved = (source: "default" | "agent_override", chips: PromptChip[]) => startingPromptsDraft({ prompt_chips: chips, prompt_chips_source: source, default_prompt_chips: defaults });
function setup() {
  const api = sdkApiFixture();
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  return { api, repository: createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher }) };
}
const signal = () => new AbortController().signal;

test("P05 offers its built-in icon palette with an app icon for every choice", () => {
  assert.deepEqual(chipIcons.map(icon => icon.value), [...PROMPT_CHIP_ICONS]);
  assert.deepEqual([...wireChipIcons], [...PROMPT_CHIP_ICONS]);
  assert.equal(new Set(chipIcons.map(icon => icon.label)).size, chipIcons.length);
  for (const icon of chipIcons) assert.ok(`chip.${icon.value}` in appIcons, `no app icon for ${icon.value}`);
});

test("P05 draft holds only what Core holds, so a read of the saved config equals an unchanged or just-saved draft", () => {
  const inherited = saved("default", defaults), own = saved("agent_override", custom), none = saved("agent_override", []);
  assert.deepEqual(inherited, { source: "default", chips: defaults, defaults });
  assert.deepEqual(none, { source: "agent_override", chips: [], defaults });
  // No client-only key anywhere in the slice.
  for (const draft of [inherited, own, none]) for (const item of draft.chips) assert.deepEqual(Object.keys(item).sort(), ["icon", "label", "prompt"]);
  // A list edited to what Core then returns is equal to the read: nothing is left to resend.
  const edited = withChips(own, [...own.chips, chip("insights", "Trends", "What changed?")], own);
  assert.deepEqual(edited, saved("agent_override", [...custom, chip("insights", "Trends", "What changed?")]));
  assert.deepEqual(newAgentStartingPrompts(), { source: "default", chips: [], defaults: [] });
  assert.deepEqual(newAgentStartingPrompts(defaults), inherited);
});

test("P05 draft: an edit makes the list the agent's own, unless an agent on the defaults is back on them", () => {
  const inherited = saved("default", defaults), own = saved("agent_override", custom);
  const added = withChips(inherited, [...inherited.chips, blankChip()], inherited);
  assert.equal(added.source, "agent_override");assert.deepEqual(added.chips[1], { icon: "chat", label: "", prompt: "" });
  // Add then remove, or change and change back: still on the defaults, not a pinned copy of them.
  assert.deepEqual(withChips(added, added.chips.slice(0, 1), inherited), inherited);
  assert.deepEqual(withChips(inherited, [{ ...defaults[0] }], inherited), inherited);
  // An agent with its own list that happens to equal the defaults keeps its own list.
  assert.equal(withChips(own, [...defaults], own).source, "agent_override");
  // Removing the last chip leaves an explicit empty list; the default source is a separate choice.
  assert.deepEqual(withChips(own, [], own), { source: "agent_override", chips: [], defaults });
  assert.deepEqual(withChips(inherited, [], inherited), { source: "agent_override", chips: [], defaults });
  assert.deepEqual(withDefaults(own), inherited);
  // With no defaults, an emptied list on a default agent is no change.
  const bare = newAgentStartingPrompts();
  assert.deepEqual(withChips(bare, [], bare), bare);
  assert.deepEqual(moved(["a", "b", "c"], 0, 1), ["b", "a", "c"]);assert.deepEqual(moved(["a", "b", "c"], 2, -1), ["a", "c", "b"]);
  const ends = ["a", "b"];assert.equal(moved(ends, 0, -1), ends);assert.equal(moved(ends, 1, 1), ends);
});

test("P05 validation is on trimmed text and names the first field to fix", () => {
  assert.deepEqual(chipProblems({ label: "  ", prompt: "\n" }), { label: "blank", prompt: "blank" });
  assert.deepEqual(chipProblems({ label: ` ${"L".repeat(120)} `, prompt: `\n${"P".repeat(4000)}\n` }), { label: null, prompt: null });
  assert.deepEqual(chipProblems({ label: "L".repeat(121), prompt: "P".repeat(4001) }), { label: "long", prompt: "long" });
  assert.equal(remaining("  abc  ", 120), 117);assert.equal(remaining("L".repeat(130), 120), 0);
  const own = saved("agent_override", custom);
  const broken: StartingPromptsDraft = { ...own, chips: [custom[0], { ...custom[1], prompt: "" }, chip("chat", "", "P".repeat(4001))] };
  assert.equal(startingPromptsValid(own), true);assert.equal(invalidChipsMessage(own), null);
  assert.equal(startingPromptsValid(broken), false);
  assert.deepEqual(startingPromptsIssues(broken).map(issue => [issue.index, issue.field]), [[1, "prompt"], [2, "label"], [2, "prompt"]]);
  assert.equal(invalidChipsMessage(broken), "Prompt 2 needs a prompt. 2 more fields need fixing.");
  assert.equal(invalidChipsMessage({ ...own, chips: [{ ...custom[0], label: "L".repeat(121) }] }), "Prompt 1 has a label over 120 characters.");
  assert.equal(invalidChipsMessage({ ...own, chips: [custom[0], { ...custom[1], prompt: "P".repeat(4001) }, chip("chat", "", "ok")] }), "Prompt 2 has a prompt over 4,000 characters. 1 more field needs fixing.");
  assert.equal(invalidChipsMessage({ ...own, chips: Array.from({ length: chipLimit + 1 }, () => custom[0]) }), "An agent can have up to 8 starting prompts.");
  // The default source sends no chips, so it is valid whatever the rows hold.
  assert.equal(startingPromptsValid({ ...broken, source: "default" }), true);
  assert.throws(() => promptChipsValue(broken), (error: unknown) => error instanceof WriteRejectedError && error.message === invalidChipsMessage(broken));
});

test("P05 sends full trimmed chip objects, [] for none and null for the defaults", () => {
  const own = saved("agent_override", custom);
  assert.deepEqual(promptChipsValue(own), custom);
  assert.deepEqual(wireChips([chip("flag", "  Renewals  ", "\n Which renewals are due? ")]), [chip("flag", "Renewals", "Which renewals are due?")]);
  for (const item of promptChipsValue(own)!) assert.deepEqual(Object.keys(item).sort(), ["icon", "label", "prompt"]);
  assert.deepEqual(promptChipsValue(saved("agent_override", [])), []);
  assert.equal(promptChipsValue(withDefaults(own)), null);
});

test("P05 confirmation needs the source as well as the list", () => {
  const config = (source: "default" | "agent_override", chips: PromptChip[]) => ({ prompt_chips: chips, prompt_chips_source: source, default_prompt_chips: defaults });
  assert.equal(startingPromptsApplied(custom, config("agent_override", custom)), true);
  assert.equal(startingPromptsApplied(custom, config("agent_override", [...custom].reverse())), false);
  assert.equal(startingPromptsApplied([], config("agent_override", [])), true);
  assert.equal(startingPromptsApplied([], config("default", defaults)), false);
  assert.equal(startingPromptsApplied(null, config("default", defaults)), true);
  // The list equals the defaults either way; only the source tells an applied write from an ignored one.
  assert.equal(startingPromptsApplied(null, config("agent_override", defaults)), false);
  assert.equal(startingPromptsApplied(defaults, config("default", defaults)), false);
  assert.equal(startingPromptsApplied(defaults, config("agent_override", defaults)), true);
  assert.equal(chipsReflected(custom, "not a list"), false);
});

test("P05 scene: hydrate, the Config field and the create payload", () => {
  const config = { prompt_chips: custom, prompt_chips_source: "agent_override", default_prompt_chips: defaults } as never;
  const baseline = p05.hydrate!(config, { id: specialistId, specialist: true })["config.chips"]!;
  assert.deepEqual(baseline, saved("agent_override", custom));
  const save = p05.save![0];
  assert.ok(save.kind === "fields");
  const repository = { cachedAgentConfig: () => null } as never;
  const fields = (draft: StartingPromptsDraft) => save.fields({ agentId: specialistId, drafts: { "config.chips": draft }, baselines: { "config.chips": baseline }, repository });
  // Unchanged: nothing is contributed, so another field's save sends no chips.
  assert.deepEqual(fields(baseline), {});
  assert.deepEqual(fields(withChips(baseline, [custom[1]], baseline)), { prompt_chips: [custom[1]] });
  assert.throws(() => fields(withChips(baseline, [...custom, blankChip()], baseline)), WriteRejectedError);
  assert.deepEqual(fields(withDefaults(baseline)), { prompt_chips: null });
  assert.equal(save.equivalent!("description", "a", "a"), undefined);
  // Compared with something other than the repository's read, the source cannot be seen:
  // a list is judged item for item and a sent null is not confirmed.
  assert.equal(save.equivalent!("prompt_chips", [custom[1]], [custom[1]]), true);
  assert.equal(save.equivalent!("prompt_chips", [custom[1]], custom), false);
  assert.equal(save.equivalent!("prompt_chips", null, defaults), false);
  // Create: untouched or default sends nothing; an own list is sent; an incomplete one is refused by name.
  assert.deepEqual(p05.createPayload!({}), {});
  assert.deepEqual(p05.createPayload!({ "config.chips": newAgentStartingPrompts(defaults) }), {});
  const start = newAgentStartingPrompts(), one = withChips(start, [chip("chat", "Plan", "Plan my week.")], start);
  assert.deepEqual(p05.createPayload!({ "config.chips": one }), { prompt_chips: [chip("chat", "Plan", "Plan my week.")] });
  assert.deepEqual(p05.createPayload!({ "config.chips": { source: "agent_override", chips: [], defaults } }), { prompt_chips: [] });
  assert.throws(() => p05.createPayload!({ "config.chips": withChips(one, [...one.chips, blankChip()], start) }), (error: unknown) => error instanceof WriteRejectedError && error.message === "Prompt 2 needs a label. 1 more field needs fixing.");
});

/** One Config save of the chips draft through the real repository, as the registry's default path does it. */
async function saveChips(repository: ReturnType<typeof setup>["repository"], id: string, draft: StartingPromptsDraft, baseline: StartingPromptsDraft) {
  const save = p05.save![0];
  assert.ok(save.kind === "fields");
  const fields = save.fields({ agentId: id, drafts: { "config.chips": draft }, baselines: { "config.chips": baseline }, repository }) as AgentFields;
  return startingPromptsDraft(await repository.updateAgentFields(id, fields, save.equivalent));
}

test("P05 through the SDK: an own list, an explicit empty list and the defaults are each confirmed with their source, for a specialist and the root agent", async () => {
  for (const id of [specialistId, rootId]) {
    const { api, repository } = setup();
    seedChips(api.state, id, { override: null, defaults });
    await repository.list(signal());
    assert.deepEqual(await repository.readStartingPrompts(id, signal()), { prompt_chips: defaults, prompt_chips_source: "default", default_prompt_chips: defaults });
    let current = saved("default", defaults);
    current = await saveChips(repository, id, withChips(current, custom, current), current);
    assert.deepEqual(current, saved("agent_override", custom));assert.deepEqual(savedOverride(api.state, id), custom);
    // An empty list is an explicit override: the defaults do not come back.
    current = await saveChips(repository, id, withChips(current, [], current), current);
    assert.deepEqual(current, saved("agent_override", []));assert.deepEqual(savedOverride(api.state, id), []);
    // null clears the override.
    current = await saveChips(repository, id, withDefaults(current), current);
    assert.deepEqual(current, saved("default", defaults));assert.equal(savedOverride(api.state, id), null);
    assert.deepEqual(api.calls.filter(call => call.method === "PATCH").map(call => call.body.prompt_chips), [custom, [], null]);
  }
});

test("P05 through the SDK: a save Core answers but does not apply is unconfirmed even when the list reads the same, and a refused one sends nothing", async () => {
  const { api, repository } = setup();
  // The agent's own list is a copy of the defaults.
  seedChips(api.state, specialistId, { override: defaults, defaults });
  await repository.list(signal());await repository.readStartingPrompts(specialistId, signal());
  const own = saved("agent_override", defaults);
  api.setWritesEnabled(false);
  await assert.rejects(saveChips(repository, specialistId, withDefaults(own), own), (error: unknown) => error instanceof WriteUnconfirmedError && (error.observed as { prompt_chips_source: string }).prompt_chips_source === "agent_override");
  await assert.rejects(saveChips(repository, specialistId, withChips(own, [], own), own), WriteUnconfirmedError);
  // And the other way: an agent on the defaults whose new own list Core does not keep.
  seedChips(api.state, specialistId, { override: null });
  await repository.readStartingPrompts(specialistId, signal());
  const inherited = saved("default", defaults);
  await assert.rejects(saveChips(repository, specialistId, { ...inherited, source: "agent_override" }, inherited), WriteUnconfirmedError);
  api.setWritesEnabled(true);
  // The SDK refuses untrimmed text and a ninth chip before any request leaves.
  const before = api.calls.length;
  await assert.rejects(repository.updateAgentFields(specialistId, { prompt_chips: [chip("chat", " padded ", "ok")] }), WriteRejectedError);
  await assert.rejects(repository.updateAgentFields(specialistId, { prompt_chips: Array.from({ length: 9 }, (_, index) => chip("chat", `Chip ${index}`, "ok")) }), WriteRejectedError);
  assert.equal(api.calls.length, before);
  assert.equal(savedOverride(api.state, specialistId), null);
});

test("P05 pre-save check: an unsendable prompt refuses the whole Save with the field to fix; a sendable or default list passes", async () => {
  const chip = (label: string, prompt: string): PromptChip => ({ icon: "chat", label, prompt });
  const draft = (chips: PromptChip[], source: StartingPromptsDraft["source"] = "agent_override"): StartingPromptsDraft => ({ source, chips, defaults: [] });
  assert.equal(startingPromptsRefusal(draft([chip("A", "a")])), undefined);
  assert.equal(startingPromptsRefusal(draft([chip("", "")], "default")), undefined);
  assert.deepEqual(startingPromptsRefusal(draft([chip("A", "a"), chip("", "b"), chip("C", "")])), {
    reason: "Prompt 2 needs a label. 1 more field needs fixing.", section: "config",
    target: { label: "Prompt 2", section: "config", selector: '[data-p05-field="label:1"]' },
  });
  assert.deepEqual(startingPromptsRefusal(draft(Array.from({ length: 9 }, (_, index) => chip(`L${index}`, "p")))), { reason: "An agent can have up to 8 starting prompts.", section: "config" });
  // Through the registry, as a Save runs it: Config and Instructions both due, nothing sent on a refusal.
  const input = { agentId: "a", repository: {} as never, baselines: { "config.chips": draft([]) } };
  const refused = await checkSave([p05], { ...input, drafts: { "config.chips": draft([chip("A", "")]) }, dirtySlices: ["config.chips", "instructions"] }, ["instructions", "config"]);
  assert.ok(refused instanceof SaveRefusedError);
  assert.equal(refused.reason, "Prompt 1 needs a prompt.");assert.equal(refused.section, "config");assert.equal(refused.scene, "P05");
  assert.deepEqual(refused.target, { label: "Prompt 1", section: "config", selector: '[data-p05-field="prompt:0"]' });
  assert.equal(await checkSave([p05], { ...input, drafts: { "config.chips": draft([chip("A", "a")]) }, dirtySlices: ["config.chips"] }, ["config"]), null);
  // Not dirty: the check is not asked.
  assert.equal(await checkSave([p05], { ...input, drafts: { "config.chips": draft([chip("A", "")]) }, dirtySlices: ["instructions"] }, ["instructions", "config"]), null);
});
