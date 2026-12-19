// P06 · Instructions before an agent exists: the pure parts of the creation draft's prompt. The browser spec
// (tests/browser/agent-create-edit/p06-creation-instructions.spec.ts) covers the behaviors end to end.
import assert from "node:assert/strict";
import test from "node:test";
import type { AgentPromptBlocks as AgentPromptBlocksList } from "../src/lib/responses/prompts.ts";
import { CreationPromptError, creationBlocksSlice, creationInstructionsMessages, creationPromptDefaults, creationPromptDraft, creationPromptFields, creationTextSlice, includePromptBlock, instructionsBlockDescription, instructionsCreateMutation, instructionsFromPrompt, instructionsLengthError, instructionsMaxLength, instructionsSavePayload, promptBlockLimit, promptOrderAllowed, removePromptBlock, resolveCreationBlocks, withInstructionsPlaced } from "../src/lib/agents/instructions.ts";
import p06 from "../src/lib/agents/scenes/p06.ts";
import p09 from "../src/lib/agents/scenes/p09.ts";
import { WriteRejectedError } from "../src/lib/agents/write-outcome.ts";
import { creationIds, seedCreationCatalogs } from "./fixtures/sdk/create.ts";
import { composeProspectivePreview, coreCatalog, createPromptRefusal, promptDefaults, seedPromptDefaults, seedProspectivePreview } from "./fixtures/sdk/instructions.ts";
import { builderBlock, requiredBlock } from "./fixtures/sdk/prompt-builder.ts";
import { createWireState } from "./fixtures/sdk/state.ts";
import { rootId, sdkApiFixture } from "./fixtures/sdk-agents-api.ts";

const capabilities = { can_edit: true, can_remove: true, can_reorder: true, can_duplicate: true, can_change_placement: true };
const fixed = { ...capabilities, can_remove: false, can_reorder: false };
const block = (id: string, lane: string, slot: string, overrides: Record<string, unknown> = {}) => ({ id, name: id, label: id === "house_rules" ? "House rules" : "", description: `${id} description`, body: `${id} body`, lane, slot_id: slot, enabled: true, capabilities, ...overrides });
const list = (blocks: unknown[], ids: string[]) => ({ blocks, prompt_block_ids: ids }) as unknown as AgentPromptBlocksList;
// A catalog as Core lists it: "identity" is fixed in place, and cuts the first part of the prompt in two.
const catalog = () => [
  // "persona" has an order; "identity" has none, as Core's own fixed blocks have none.
  block("persona", "agent_instructions", "agent_instructions:0", { order: 10 }),
  block("identity", "agent_instructions", "agent_instructions:locked:identity", { capabilities: fixed }),
  block("tone", "conversation_context", "conversation_context:0"), block("house_rules", "conversation_context", "conversation_context:0"), block("escalation", "conversation_context", "conversation_context:0"),
  block("retired", "conversation_context", "conversation_context:0", { enabled: false }),
  block("reminder_dates", "reminders", "reminders:0"),
];
const defaults = () => creationPromptDefaults(list(catalog(), ["persona", "identity", "tone", "house_rules", "reminder_dates", "gone", "tone"]));
const mutation = (body: string) => ({ action: "create", block_id: "instructions", block_type: "static", body, description: instructionsBlockDescription, message: "system", mode: "cached", scope: "conversation", tags: [] });
const signal = () => new AbortController().signal;
const refusedWith = (message: string, field: "text" | "blocks" | null) => (error: unknown) => error instanceof CreationPromptError && error instanceof WriteRejectedError && error.message === message && error.field === field;

test("the default catalog leaves out the instructions block and disabled blocks, and its selection names configurable blocks only", () => {
  const read = defaults();
  assert.deepEqual(read.blocks.map(item => item.id), ["persona", "identity", "tone", "house_rules", "escalation", "reminder_dates"]);
  // The default selection keeps its order. A block that is always included is never named (Core refuses its ID); an unknown or repeated ID is dropped.
  assert.deepEqual(read.ids, ["persona", "tone", "house_rules", "reminder_dates"]);
  assert.deepEqual(read.blocks.map(item => item.label), ["Persona", "Identity", "Tone", "House rules", "Escalation", "Reminder Dates"]);
  assert.deepEqual(read.blocks.find(item => item.id === "identity"), { id: "identity", label: "Identity", description: "identity description", lane: "agent_instructions", slot_id: "agent_instructions:locked:identity", removable: false, movable: false });
  // The instructions block has a place though it is never a choice: last in its part of the prompt, in that part's last slot.
  assert.deepEqual(read.slots.slice(0, 3), [{ id: "persona", slot_id: "agent_instructions:0" }, { id: "identity", slot_id: "agent_instructions:locked:identity" }, { id: "instructions", slot_id: "agent_instructions:1" }]);
  // Core sorts a part by order, then ID, and the created instructions block has no order: among order-less blocks it
  // sorts by ID, so it can come before a fixed block ("safety") and before an order-less choice ("zeta"), in an earlier slot than the part's last.
  const sorted = creationPromptDefaults(list([block("persona", "agent_instructions", "agent_instructions:0", { order: 10 }), block("alpha", "agent_instructions", "agent_instructions:0"), block("identity", "agent_instructions", "agent_instructions:locked:identity", { capabilities: fixed }),
    block("safety", "agent_instructions", "agent_instructions:locked:safety", { capabilities: fixed }), block("zeta", "agent_instructions", "agent_instructions:2"), block("tone", "conversation_context", "conversation_context:0")], ["persona", "alpha", "zeta", "tone"]));
  assert.deepEqual(sorted.slots.map(item => item.id), ["persona", "alpha", "identity", "instructions", "safety", "zeta", "tone"]);
  assert.deepEqual(sorted.slots[3], { id: "instructions", slot_id: "agent_instructions:1" });
  assert.deepEqual(withInstructionsPlaced(["persona", "alpha", "zeta", "tone"], sorted), ["persona", "alpha", "instructions", "zeta", "tone"]);
  // With no fixed block between them, it shares the slot of the order-less blocks around it.
  assert.deepEqual(creationPromptDefaults(list([block("alpha", "agent_instructions", "agent_instructions:0"), block("zeta", "agent_instructions", "agent_instructions:0")], [])).slots, [{ id: "alpha", slot_id: "agent_instructions:0" }, { id: "instructions", slot_id: "agent_instructions:0" }, { id: "zeta", slot_id: "agent_instructions:0" }]);
  // A catalog that already lists an instructions block: it is still not a choice, and its own slot is used.
  const listed = creationPromptDefaults(list([block("instructions", "agent_instructions", "agent_instructions:0"), ...catalog()], ["instructions", "persona", "tone"]));
  assert.deepEqual(listed.blocks.map(item => item.id).includes("instructions"), false);
  assert.deepEqual(listed.ids, ["persona", "tone"]);
  assert.deepEqual(listed.slots[0], { id: "instructions", slot_id: "agent_instructions:0" });
});

test("including a block places it by slot, and a block that is always included is never added", () => {
  const read = defaults(), ids = ["persona", "tone", "house_rules", "reminder_dates"];
  assert.deepEqual(includePromptBlock(ids, "escalation", read), ["persona", "tone", "house_rules", "escalation", "reminder_dates"]);
  assert.deepEqual(includePromptBlock(ids, "tone", read), ids, "an included block is not added twice");
  // With none of its slot included, it takes its slot's place.
  assert.deepEqual(includePromptBlock(["persona", "reminder_dates"], "tone", read), ["persona", "tone", "reminder_dates"]);
  assert.deepEqual(includePromptBlock(["tone"], "persona", read), ["persona", "tone"]);
  assert.deepEqual(includePromptBlock(ids, "identity", read), ids, "a managed block is not a choice");
  assert.deepEqual(includePromptBlock(ids, "unknown", read), ids);
  assert.deepEqual(removePromptBlock(ids, "tone"), ["persona", "house_rules", "reminder_dates"]);
});

test("a block changes places only inside its slot", () => {
  const read = creationPromptDefaults(list([...catalog(), block("pinned", "reminders", "reminders:locked:pinned", { capabilities: fixed }), block("reminder_late", "reminders", "reminders:1")], []));
  const ids = ["persona", "tone", "house_rules", "escalation", "reminder_dates", "reminder_late"];
  assert.equal(promptOrderAllowed(ids, ["persona", "house_rules", "tone", "escalation", "reminder_dates", "reminder_late"], read), true);
  // A drag over more than one block of the slot, either way.
  assert.equal(promptOrderAllowed(ids, ["persona", "escalation", "tone", "house_rules", "reminder_dates", "reminder_late"], read), true);
  assert.equal(promptOrderAllowed(ids, ["persona", "house_rules", "escalation", "tone", "reminder_dates", "reminder_late"], read), true);
  assert.equal(promptOrderAllowed(ids, ids, read), true, "the same order");
  assert.equal(promptOrderAllowed(ids, ["persona", "tone", "house_rules", "reminder_dates", "escalation", "reminder_late"], read), false, "into another part of the prompt");
  assert.equal(promptOrderAllowed(ids, ["tone", "persona", "house_rules", "escalation", "reminder_dates", "reminder_late"], read), false, "out of its slot");
  // The same part of the prompt, but a fixed block lies between them: two slots.
  assert.equal(promptOrderAllowed(ids, ["persona", "tone", "house_rules", "escalation", "reminder_late", "reminder_dates"], read), false, "past a fixed block of its own part");
  assert.equal(promptOrderAllowed(ids, ["persona", "tone", "house_rules", "escalation", "reminder_dates"], read), false, "membership changed");
  assert.equal(promptOrderAllowed(ids, ["persona", "tone", "tone", "escalation", "reminder_dates", "reminder_late"], read), false, "a duplicate");
  assert.equal(promptOrderAllowed(ids, ["persona", "escalation", "house_rules", "tone", "reminder_dates", "reminder_late"], read), false, "two blocks moved at once");
});

test("the agent instructions take their slot's place, first within it", () => {
  const read = defaults();
  // Their slot follows the fixed block of "Agent instructions", so a block of the slot before it stays ahead.
  assert.deepEqual(withInstructionsPlaced(["persona", "tone", "reminder_dates"], read), ["persona", "instructions", "tone", "reminder_dates"]);
  assert.deepEqual(withInstructionsPlaced(["tone"], read), ["instructions", "tone"]);
  assert.deepEqual(withInstructionsPlaced([], read), ["instructions"]);
  assert.deepEqual(withInstructionsPlaced(["instructions", "persona"], read), ["persona", "instructions"], "placed once, wherever it was");
  // Sharing a slot with other blocks, they come first of that slot.
  const shared = creationPromptDefaults(list([block("persona", "agent_instructions", "agent_instructions:0"), block("tone", "conversation_context", "conversation_context:0")], []));
  assert.deepEqual(withInstructionsPlaced(["persona", "tone"], shared), ["instructions", "persona", "tone"]);
  // What is sent is what Core accepts: the fixture's copy of Core's rules has no objection.
  const state = createWireState();
  seedPromptDefaults(state, { blocks: [builderBlock("persona", "agent_instructions"), requiredBlock("identity", "agent_instructions"), builderBlock("tone", "conversation_context")] });
  const wire = creationPromptDefaults({ blocks: promptDefaults(state).blocks, prompt_block_ids: promptDefaults(state).blockIds } as unknown as AgentPromptBlocksList);
  const draft = creationPromptDraft("Be brief.", withInstructionsPlaced(wire.ids, wire));
  assert.deepEqual(draft.prompt_block_ids, ["persona", "instructions", "tone"]);
  assert.equal(createPromptRefusal(state, draft as never), null);
  assert.deepEqual(createPromptRefusal(state, { ...draft, prompt_block_ids: ["instructions", "persona", "tone"] }), { status: 422, detail: "prompt_block_ids cannot reorder blocks across locked slots" });
});

test("the creation composition stages instructions only for nonblank trimmed text, with the saved-agent mutation", () => {
  assert.deepEqual(creationPromptDraft("  Be brief.\n", ["tone", "house_rules"]), { prompt_block_ids: ["instructions", "tone", "house_rules"], block_mutations: [mutation("Be brief.")] });
  assert.deepEqual(creationPromptDraft(" \n\t", ["tone"]), { prompt_block_ids: ["tone"] });
  assert.deepEqual(creationPromptDraft(undefined, []), { prompt_block_ids: [] });
  // An instructions ID already placed in the selection stays there, is never sent twice, and never without its text.
  assert.deepEqual(creationPromptDraft("x", ["tone", "instructions"]).prompt_block_ids, ["tone", "instructions"]);
  assert.deepEqual(creationPromptDraft("x", ["instructions", "tone", "instructions"]).prompt_block_ids, ["instructions", "tone"]);
  assert.deepEqual(creationPromptDraft("", ["instructions", "tone"]), { prompt_block_ids: ["tone"] });
  // The same mutation a saved agent's first instructions create.
  const none = instructionsFromPrompt({ config: { prompt_block_ids: ["tone"], effective_prompt_block_ids: ["tone"], revision: 7, catalog_revision: "a".repeat(64) }, blocks: list([block("tone", "conversation_context", "conversation_context:0", { source_kind: "literal", ownership: "agent", revision: 1 })], []) } as never);
  assert.deepEqual(instructionsSavePayload(none, "First text")?.block_mutations, [instructionsCreateMutation("First text")]);
  assert.deepEqual(instructionsCreateMutation("First text"), mutation("First text"));
});

test("the create request names no blocks while the draft is untouched, and exactly the draft once it is not", () => {
  assert.deepEqual(p06.createPayload!({}), {});
  assert.deepEqual(p06.createPayload!({ [creationTextSlice]: "  " }), {}, "blank text stages nothing");
  assert.deepEqual(p06.createPayload!({ [creationBlocksSlice]: [] }), { prompt_block_ids: [] }, "an explicit empty selection is sent as empty");
  assert.deepEqual(p06.createPayload!({ [creationBlocksSlice]: ["house_rules", "tone"] }), { prompt_block_ids: ["house_rules", "tone"] });
  assert.deepEqual(p06.createPayload!({ [creationTextSlice]: " Be brief. ", [creationBlocksSlice]: ["persona", "instructions", "tone"] }), { prompt_block_ids: ["persona", "instructions", "tone"], block_mutations: [mutation("Be brief.")] });
  // Text with no settled selection would create an agent whose prompt is the instructions alone: refused before any request.
  assert.throws(() => creationPromptFields({ [creationTextSlice]: "Be brief." }), refusedWith(creationInstructionsMessages.defaultsUnavailable, null));
  const many = Array.from({ length: promptBlockLimit }, (_, index) => `block_${index}`);
  assert.deepEqual(creationPromptFields({ [creationBlocksSlice]: many }).prompt_block_ids?.length, promptBlockLimit);
  assert.throws(() => creationPromptFields({ [creationTextSlice]: "x", [creationBlocksSlice]: many }), refusedWith(creationInstructionsMessages.tooMany(26), "blocks"));
  assert.throws(() => creationPromptFields({ [creationTextSlice]: "x".repeat(instructionsMaxLength + 1), [creationBlocksSlice]: [] }), refusedWith("Agent instructions can have up to 64,000 characters. This text has 64,001.", "text"));
});

test("instruction text is limited as Core limits a block body, counting characters as Core does", () => {
  assert.equal(instructionsLengthError("x".repeat(instructionsMaxLength)), "");
  assert.equal(instructionsLengthError("x".repeat(instructionsMaxLength + 1)), "Agent instructions can have up to 64,000 characters. This text has 64,001.");
  // An emoji is one character to Core, two UTF-16 units here.
  assert.equal(instructionsLengthError("😀".repeat(instructionsMaxLength)), "");
  assert.equal(instructionsLengthError("😀".repeat(instructionsMaxLength + 1)), "Agent instructions can have up to 64,000 characters. This text has 64,001.");
});

test("a saved agent's Save is refused for text over the limit before anything is read", async () => {
  let reads = 0;
  const repository = { mode: "live", async checkInstructions() { reads++;return null; } };
  const check = p09.save![0].check!;
  await check({ agentId: "a", drafts: { "instructions.base": "x".repeat(instructionsMaxLength) }, baselines: {}, repository, signal: signal() } as never);
  assert.equal(reads, 1);
  await assert.rejects(async () => { await check({ agentId: "a", drafts: { "instructions.base": "x".repeat(instructionsMaxLength + 1) }, baselines: {}, repository, signal: signal() } as never); },
    (error: unknown) => (error as { kind?: string }).kind === "tooLong" && (error as Error).message === "Agent instructions can have up to 64,000 characters. This text has 64,001." && (error as { target?: { selector: string } }).target?.selector === "#agent-instructions");
  assert.equal(reads, 1, "the refusal comes before the read");
});

test("Create reads the default blocks again whenever it will name blocks, and settles the selection against them", async () => {
  let reads = 0;
  const repository = { async defaultPromptBlocks() { reads++;return list(catalog(), ["persona", "tone"]); } };
  assert.deepEqual(await p06.createResolve!({ values: {}, repository, signal: signal() }), {});
  assert.deepEqual(await p06.createResolve!({ values: { [creationTextSlice]: " " }, repository, signal: signal() }), {});
  assert.equal(reads, 0, "an untouched draft names no blocks, so nothing is read");
  // Text with an untouched selection: the defaults, with the instructions at their place.
  const settled = await p06.createResolve!({ values: { [creationTextSlice]: "Be brief." }, repository, signal: signal() });
  assert.deepEqual(settled, { [creationBlocksSlice]: ["persona", "instructions", "tone"] });assert.equal(reads, 1);
  assert.deepEqual(p06.createPayload!({ [creationTextSlice]: "Be brief.", ...settled }), { prompt_block_ids: ["persona", "instructions", "tone"], block_mutations: [mutation("Be brief.")] });
  // A changed selection is checked too, and put in slot order with each slot's own order kept.
  assert.deepEqual(await p06.createResolve!({ values: { [creationBlocksSlice]: ["house_rules", "tone", "persona"] }, repository, signal: signal() }), { [creationBlocksSlice]: ["persona", "house_rules", "tone"] });
  assert.deepEqual(await p06.createResolve!({ values: { [creationTextSlice]: "Be brief.", [creationBlocksSlice]: [] }, repository, signal: signal() }), { [creationBlocksSlice]: ["instructions"] });
  assert.equal(reads, 3);
  // A selected block that is gone, disabled or no longer a choice refuses Create and is named.
  await assert.rejects(resolveCreationBlocks({ [creationBlocksSlice]: ["tone", "dropped_block"] }, repository, signal()), (error: unknown) => refusedWith(creationInstructionsMessages.gone(["Dropped Block"]), "blocks")(error) && (error as CreationPromptError).gone.join() === "dropped_block");
  await assert.rejects(resolveCreationBlocks({ [creationTextSlice]: "x", [creationBlocksSlice]: ["retired", "identity"] }, repository, signal()), refusedWith(creationInstructionsMessages.gone(["Retired", "Identity"]), "blocks"));
  assert.equal(creationInstructionsMessages.gone(["Tone"]), "The prompt block Tone is no longer available. Check the blocks to include, then create the agent again.");
  // Over the limit once the instructions are counted.
  const many = Array.from({ length: promptBlockLimit }, (_, index) => block(`b${index}`, "conversation_context", "conversation_context:0"));
  const full = { async defaultPromptBlocks() { return list(many, many.map(item => item.id)); } };
  assert.equal((await resolveCreationBlocks({ [creationBlocksSlice]: many.map(item => item.id) }, full, signal()))[creationBlocksSlice]?.length, promptBlockLimit);
  await assert.rejects(resolveCreationBlocks({ [creationTextSlice]: "x" }, full, signal()), refusedWith("A prompt can include up to 25 blocks, counting the agent instructions. This draft has 26.", "blocks"));
  // Text over the length limit refuses before the read.
  const before = reads;
  await assert.rejects(resolveCreationBlocks({ [creationTextSlice]: "x".repeat(instructionsMaxLength + 1) }, repository, signal()), refusedWith("Agent instructions can have up to 64,000 characters. This text has 64,001.", "text"));
  assert.equal(reads, before);
  const unavailable = refusedWith(creationInstructionsMessages.defaultsUnavailable, null);
  await assert.rejects(resolveCreationBlocks({ [creationTextSlice]: "Be brief." }, { async defaultPromptBlocks() { throw new Error("503"); } }, signal()), unavailable);
  await assert.rejects(resolveCreationBlocks({ [creationBlocksSlice]: ["tone"] }, {}, signal()), unavailable);
  // Aborted while reading (the create step's time limit): refused, never a late answer used.
  const stop = new AbortController();
  await assert.rejects(resolveCreationBlocks({ [creationTextSlice]: "Be brief." }, { async defaultPromptBlocks() { stop.abort();return list([], []); } }, stop.signal), unavailable);
});

// ---- The wire fixture: Core's catalog order, slots and selection rules ----------------------------
test("the fixture lists a catalog as Core does and its default selection names configurable blocks only", () => {
  const state = createWireState();
  seedPromptDefaults(state, { blocks: [builderBlock("citations", "conversation_context"), builderBlock("reminder", "reminders"), requiredBlock("company", "conversation_context"), builderBlock("policy", "conversation_context"), builderBlock("persona", "agent_instructions"), builderBlock("off", "conversation_context", { enabled: false })] });
  const read = promptDefaults(state);
  assert.deepEqual(read.blocks.map(item => [item.id, item.slot_id]), [["persona", "agent_instructions:0"], ["citations", "conversation_context:0"], ["company", "conversation_context:locked:company"], ["policy", "conversation_context:1"], ["off", "conversation_context:1"], ["reminder", "reminders:0"]]);
  assert.deepEqual(read.blockIds, ["persona", "citations", "policy", "reminder"]);
  assert.equal(createPromptRefusal(state, { prompt_block_ids: read.blockIds }), null);
  assert.deepEqual(coreCatalog([]), []);
  // Blocks without an order (Core's own fixed blocks, and every created block) sort by ID after the ordered blocks of their part.
  const unordered = createWireState();
  seedPromptDefaults(unordered, { blocks: [requiredBlock("safety", "agent_instructions", { order: null }), builderBlock("zeta", "agent_instructions", { order: null }), builderBlock("persona", "agent_instructions"), requiredBlock("identity", "agent_instructions", { order: null }), builderBlock("alpha", "agent_instructions", { order: null })] });
  assert.deepEqual(promptDefaults(unordered).blocks.map(item => [item.id, item.slot_id]), [["persona", "agent_instructions:0"], ["alpha", "agent_instructions:0"], ["identity", "agent_instructions:locked:identity"], ["safety", "agent_instructions:locked:safety"], ["zeta", "agent_instructions:2"]]);
  // The created instructions block lands between the two fixed blocks; the app's placement is the one Core accepts, and Xplor's "first of all" is not.
  const placed = withInstructionsPlaced(["persona", "alpha", "zeta"], creationPromptDefaults(list(promptDefaults(unordered).blocks, [])));
  assert.deepEqual(placed, ["persona", "alpha", "instructions", "zeta"]);
  assert.equal(createPromptRefusal(unordered, { prompt_block_ids: placed, block_mutations: [mutation("x")] }), null);
  assert.deepEqual(createPromptRefusal(unordered, { prompt_block_ids: ["instructions", "persona", "alpha", "zeta"], block_mutations: [mutation("x")] }), { status: 422, detail: "prompt_block_ids cannot reorder blocks across locked slots" });
});

test("Core's selection rules, in Core's words", () => {
  const state = createWireState();
  seedPromptDefaults(state, { blocks: [builderBlock("persona", "agent_instructions"), builderBlock("citations", "conversation_context"), requiredBlock("company", "conversation_context"), builderBlock("policy", "conversation_context"), builderBlock("off", "conversation_context", { enabled: false })] });
  const refused = (ids: unknown) => createPromptRefusal(state, { prompt_block_ids: ids });
  assert.equal(refused(["persona", "citations", "policy"]), null);
  assert.equal(refused([]), null);
  assert.deepEqual(refused(["persona", "company"]), { status: 422, detail: "prompt_block_ids cannot include managed blocks: ['company']" });
  assert.deepEqual(refused(["nope", "persona", "gone"]), { status: 422, detail: "prompt_block_ids reference unavailable blocks: ['nope', 'gone']" });
  assert.deepEqual(refused(["off"]), { status: 422, detail: "prompt_block_ids cannot include disabled blocks: ['off']" });
  assert.deepEqual(refused(["policy", "citations"]), { status: 422, detail: "prompt_block_ids cannot reorder blocks across locked slots" });
  assert.deepEqual(refused(["citations", "persona"]), { status: 422, detail: "prompt_block_ids cannot reorder blocks across locked slots" });
  assert.deepEqual(refused(["persona", "persona"]), { status: 422, detail: "duplicate prompt_block_ids value 'persona'" });
  assert.deepEqual(refused(["persona", 4]), { status: 422, detail: "prompt_block_ids at index 1 must be a string" });
  assert.deepEqual(refused([""]), { status: 422, detail: "prompt_block_ids at index 0 cannot be blank" });
  assert.deepEqual(refused([" persona"]), { status: 422, detail: "prompt_block_ids at index 0 cannot contain leading or trailing whitespace" });
  assert.deepEqual(refused("persona"), { status: 422, detail: "prompt_block_ids must be a list" });
  assert.deepEqual(refused(Array.from({ length: 26 }, (_, index) => `b${index}`)), { status: 422, detail: "prompt_block_ids cannot contain more than 25 entries" });
  // The create request's prompt fields.
  assert.equal(createPromptRefusal(state, {}), null, "no prompt_block_ids: Core applies its defaults");
  assert.deepEqual(createPromptRefusal(state, { block_mutations: [mutation("x")] }), { status: 422, detail: "block_mutations require prompt_block_ids" });
  assert.deepEqual(createPromptRefusal(state, { prompt_block_ids: ["persona"], block_mutations: [mutation("x")] }), { status: 422, detail: "Created prompt blocks must be selected in prompt_block_ids: ['instructions']" });
  assert.deepEqual(createPromptRefusal(state, { prompt_block_ids: ["instructions"], block_mutations: [mutation("x".repeat(64_001))] }), { status: 422, detail: "body: String should have at most 64000 characters" });
  assert.deepEqual(createPromptRefusal(state, { prompt_block_ids: ["persona", "company", "policy"] }), { status: 422, detail: "prompt_block_ids cannot include managed blocks: ['company']" });
  assert.equal(createPromptRefusal(state, { prompt_block_ids: ["persona", "instructions", "citations"], block_mutations: [mutation("x")] }), null);
});

// ---- The wire fixture's prospective preview: one owner, every SDK input read ----------------------
const base = { name: "Planner", description: "Plans the week.", voice: "friendly", style: "balanced", verbosity: "high", invocation_mode: "direct", prompt_config: { prompt_block_ids: [] as string[] } };
const create = (id: string, body: string, extra: Record<string, unknown> = {}) => ({ action: "create", block_id: id, block_type: "static", body, description: "", message: "system", mode: "cached", scope: "conversation", tags: [], ...extra });
function seeded() {
  const state = createWireState();
  seedCreationCatalogs(state);
  seedPromptDefaults(state, { blocks: [builderBlock("tone", "conversation_context", { body: "Tone body." }), requiredBlock("company", "conversation_context", { body: "Company body." }), builderBlock("empty", "conversation_context", { body: null as never })] });
  return state;
}
const preview = (state: ReturnType<typeof createWireState>, body: Record<string, unknown>) => { const result = composeProspectivePreview(state, body);if (!("preview" in result)) throw new Error(`${result.status} ${JSON.stringify(result.detail)}`);return parsePreview(result.preview); };
const refusal = (state: ReturnType<typeof createWireState>, body: Record<string, unknown>) => { const result = composeProspectivePreview(state, body);return "preview" in result ? null : [result.status, result.detail]; };
// Typed for the assertions only; tests/sdk-wire-fixture.test.ts runs the answer through the installed SDK's parser.
const parsePreview = (value: Record<string, unknown>) => value as { system_prompt: string; messages: { role: string; content: string }[]; assigned_blocks: { block_id: string; label: string }[]; rendered_blocks: { block_id: string; body: string }[]; invocation_mode: string; unavailable_sections: unknown[] };

test("the prospective preview fixture renders identity, preferences, mode, resources, blocks and the message", () => {
  const state = seeded(), before = JSON.stringify([...state.prompts]);
  const full = preview(state, { ...base, invocation_mode: "delegated", message: "What is due?", client_timezone: "Europe/London", skill_ids: [creationIds.alphaSkill], tool_ids: [creationIds.findTimeTool], artifact_type_ids: [creationIds.reportArtifact], knowledge_base_ids: [creationIds.policiesKb],
    prompt_config: { prompt_block_ids: ["instructions", "tone", "empty", "aside"], block_mutations: [create("instructions", "Be brief."), create("aside", "Asked as the user.", { message: "user" })] } });
  // The block that is always included is in the prompt at its place, though the selection never names it.
  assert.equal(full.system_prompt, ["You are Planner. Plans the week.", "Voice: friendly. Style: balanced. Verbosity: high.", "Invoked by another agent.", "Tools: Find a time.", "Skills: Alpha skill.", "Artifacts: Status report.", "Knowledge bases: Policies.", "Be brief.", "Tone body.", "Company body."].join("\n\n"));
  assert.deepEqual(full.messages, [{ role: "user", content: "Asked as the user." }, { role: "user", content: "What is due?" }]);
  assert.deepEqual(full.assigned_blocks.map(block => block.block_id), ["instructions", "tone", "company", "empty", "aside"]);
  assert.deepEqual(full.rendered_blocks, [{ block_id: "instructions", body: "Be brief." }, { block_id: "tone", body: "Tone body." }, { block_id: "company", body: "Company body." }, { block_id: "aside", body: "Asked as the user." }]);
  assert.equal(full.invocation_mode, "delegated");assert.deepEqual(full.unavailable_sections, []);
  // Direct, with nothing optional: no mode line, no resources, no messages.
  assert.equal(preview(state, { ...base, prompt_config: { prompt_block_ids: ["tone"] } }).system_prompt, "You are Planner. Plans the week.\n\nVoice: friendly. Style: balanced. Verbosity: high.\n\nTone body.\n\nCompany body.");
  assert.deepEqual(preview(state, { ...base, message: null, client_timezone: null }).messages, []);
  seedProspectivePreview(state, "Pinned.");
  assert.equal(preview(state, base).system_prompt, "Pinned.");
  assert.equal(JSON.stringify([...state.prompts]), before, "a preview changes no saved prompt");
});

test("the prospective preview fixture refuses what the SDK type or Core would not accept", () => {
  const state = seeded(), config = (value: Record<string, unknown>) => ({ ...base, prompt_config: value });
  assert.deepEqual(refusal(state, { ...base, name: " " }), [422, "Invalid prospective prompt preview"]);
  assert.deepEqual(refusal(state, { ...base, description: undefined }), [422, "Invalid prospective prompt preview"]);
  for (const key of ["voice", "style", "verbosity"]) assert.deepEqual(refusal(state, { ...base, [key]: "loud" }), [422, `Invalid ${key}`]);
  assert.deepEqual(refusal(state, { ...base, invocation_mode: "batch" }), [422, "Invalid invocation_mode"]);
  assert.deepEqual(refusal(state, { ...base, message: 4 }), [422, "Invalid prospective prompt preview"]);
  assert.deepEqual(refusal(state, { ...base, client_timezone: 4 }), [422, "Invalid prospective prompt preview"]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: "tone" })), [422, "Invalid prompt configuration"]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: Array.from({ length: 26 }, () => "tone") })), [422, "Invalid prompt configuration"]);
  // Core's selection rules, as its preview answers them.
  const composition = (error: string) => [400, { message: "Invalid prompt composition", error }];
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["missing"] })), composition("prompt_block_ids reference unavailable blocks: ['missing']"));
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["tone", "company"] })), composition("prompt_block_ids cannot include managed blocks: ['company']"));
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["empty", "tone"] })), composition("prompt_block_ids cannot reorder blocks across locked slots"));
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["tone", "instructions"], block_mutations: [create("instructions", "x")] })), composition("prompt_block_ids cannot reorder blocks across locked slots"));
  // The ID list's own form is checked with the mutations, so Core names it differently (app/endpoints/prompts.py).
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["tone", "tone"] })), [400, { message: "Invalid prompt block mutation", error: "duplicate prompt_block_ids value 'tone'" }]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: [" tone"] })), [400, { message: "Invalid prompt block mutation", error: "prompt_block_ids at index 0 cannot contain leading or trailing whitespace" }]);
  // A block created disabled cannot be selected, and a created block must be selected: Core previews neither.
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["off"], block_mutations: [create("off", "Never shown.", { enabled: false })] })), composition("prompt_block_ids cannot include disabled blocks: ['off']"));
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["x"], block_mutations: [create("x", "y".repeat(64_001))] })), [422, "body: String should have at most 64000 characters"]);
  for (const action of ["update", "reset"]) assert.deepEqual(refusal(state, config({ prompt_block_ids: ["tone"], block_mutations: [{ action, block_id: "tone", expected_revision: 1 }] })), [422, "Only create block mutations are valid for a prospective preview"]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["x"], block_mutations: [{ action: "create", block_id: "x", body: "only a body" }] })), [422, "Invalid prompt block mutation"]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: ["x"], block_mutations: [create("x", "a"), create("x", "b")] })), [422, "block_mutations contains duplicate block ids"]);
  assert.deepEqual(refusal(state, config({ prompt_block_ids: [], block_mutations: [create("x", "a")] })), [422, "Created prompt blocks must be selected in prompt_block_ids"]);
  assert.deepEqual(refusal(state, { ...base, skill_ids: "alpha" }), [422, "skill_ids must be an array of strings"]);
  for (const [key, label] of [["tool_ids", "tool"], ["skill_ids", "skill"], ["artifact_type_ids", "artifact"], ["knowledge_base_ids", "knowledge base"]]) assert.deepEqual(refusal(state, { ...base, [key]: ["nope"] }), [400, `Selected ${label} ids are unavailable: nope`]);
});

test("the synthetic create endpoint refuses the prompt fields Core refuses, and creates nothing", async () => {
  const api = sdkApiFixture();
  seedPromptDefaults(api.state, { blocks: [builderBlock("persona", "agent_instructions"), builderBlock("citations", "conversation_context"), requiredBlock("company", "conversation_context"), builderBlock("policy", "conversation_context")] });
  const post = (body: Record<string, unknown>) => api.fetcher(`https://sdk.example.invalid/api/v1/agents`, { method: "POST", body: JSON.stringify({ name: "helper", description: "Helps", parent_ids: [rootId], ...body }) });
  const before = api.state.subs.length;
  const managed = await post({ prompt_block_ids: ["persona", "company", "policy"] });
  assert.equal(managed.status, 422);assert.deepEqual(await managed.json(), { detail: "prompt_block_ids cannot include managed blocks: ['company']" });
  const acrossSlots = await post({ prompt_block_ids: ["policy", "citations"] });
  assert.equal(acrossSlots.status, 422);assert.deepEqual(await acrossSlots.json(), { detail: "prompt_block_ids cannot reorder blocks across locked slots" });
  const unselected = await post({ prompt_block_ids: ["persona"], block_mutations: [mutation("x")] });
  assert.equal(unselected.status, 422);
  assert.equal(api.state.subs.length, before, "a refused create adds no agent");
  const created = await post({ prompt_block_ids: ["persona", "instructions", "citations", "policy"], block_mutations: [mutation("x")] });
  assert.equal(created.status, 201);
  assert.equal(api.state.subs.length, before + 1);
});
