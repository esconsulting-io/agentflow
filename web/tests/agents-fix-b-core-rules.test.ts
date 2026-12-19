// Fix B · The synthetic Core's prompt save follows the Core checkout, and the instruction save is
// judged by it: Core's order of refusals, its rule for a selection applied to every prompt, the
// agent's own copy of a shared block at revision 1, and a catalog revision that moves with a block.
// Sources (the Core checkout at /Users/andyswansburg/projects/agentflow, commit 7983f3979; it may not
// match deployed Core): app/endpoints/prompts.py `_save_and_persist`, framework/database/postgresql.py
// `publish_tenant_prompt_config`, framework/prompts/catalog.py `prompt_block_catalog_item`.
import assert from "node:assert/strict";
import test from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import type { AgentPromptBlocks as AgentPromptBlocksList } from "../src/lib/responses/prompts.ts";
import { InstructionsSaveError, instructionsFromPrompt, instructionsSavePayload, instructionsSlots } from "../src/lib/agents/instructions.ts";
import { blockLabel, builderBlocks, createdNotIncluded, createdNotIncludedNote, includeBlock, rememberOrder, removeBlock, type PromptComposition } from "../src/lib/agents/prompt-builder.ts";
import type { PromptBlockCatalogItem } from "../src/lib/responses/prompts.ts";
import { promptSelectionError } from "./fixtures/sdk/prompt-rules.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { coreLabel, instructionsBlock, managedBlock, nextCatalogRevision, seedPrompt, wireBlock } from "./fixtures/sdk/instructions.ts";
import { builderBlock, requiredBlock, seedBuilderPrompt } from "./fixtures/sdk/prompt-builder.ts";
import type { WirePromptState } from "./fixtures/sdk/state.ts";

const signal = () => new AbortController().signal;
type Api = ReturnType<typeof sdkApiFixture>;
const path = (api: Api) => `http://core.test/api/v1/agents/${specialistId}/prompt-blocks`;

async function put(api: Api, prompt: WirePromptState, body: Record<string, unknown>) {
  const response = await api.fetcher(path(api), { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify({ expected_revision: prompt.config.revision, expected_catalog_revision: prompt.config.catalog_revision, ...body }) });
  return [response.status, JSON.stringify(await response.json())] as const;
}
const update = (id: string, body: string, revision?: number) => ({ action: "update", block_id: id, ...(revision === undefined ? {} : { expected_revision: revision }), body });
const builderSeed = (api: Api) => seedBuilderPrompt(api.state, specialistId, {
  blocks: [
    instructionsBlock("Saved text"),
    builderBlock("tone", "conversation_context", { label: "Tone", body: "Be warm.", revision: 6 }),
    builderBlock("account_context", "conversation_context", { label: "Account context", body: "Pro plan.", ownership: "agent", owner_agent_id: specialistId, revision: 3 }),
    requiredBlock("safety_rules", "conversation_context", { label: "Safety rules", body: "Never share secrets." }),
    builderBlock("glossary", "conversation_context", { label: "Glossary", body: "A seat is a user." }),
  ],
  blockIds: ["instructions", "tone", "account_context"],
});

test("Fix B fixture: the first edit of a shared block is the agent's own copy at revision 1, and every later edit must carry that copy's revision", async () => {
  const api = sdkApiFixture(), prompt = builderSeed(api), ids = ["instructions", "tone", "account_context"];
  const tone = () => prompt.blocks.find(block => block.id === "tone")!;
  assert.deepEqual([tone().ownership, tone().owner_agent_id, tone().revision], ["tenant", null, 6]);
  // A revision sent for a shared block must be the shared block's own.
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Stale.", 5)] }))[0], 409);
  assert.equal(tone().body, "Be warm.");
  // Without one (the app sends none for a block the agent does not own), Core makes the agent's copy at revision 1.
  const catalog = prompt.config.catalog_revision;
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Be direct.")] }))[0], 200);
  assert.deepEqual([tone().ownership, tone().owner_agent_id, tone().revision, tone().body], ["agent", specialistId, 1, "Be direct."]);
  assert.notEqual(prompt.config.catalog_revision, catalog, "the catalog's revision moved with the block");
  // The copy is versioned: an edit with no revision, or a stale one, is refused and changes nothing.
  assert.deepEqual(await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Unversioned.")] }), [409, JSON.stringify({ detail: "Prompt block revision conflict" })]);
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Stale.", 6)] }))[0], 409);
  assert.equal(tone().body, "Be direct.");
  // The second edit, with revision 1, is revision 2.
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Be brief.", 1)] }))[0], 200);
  assert.deepEqual([tone().revision, tone().body], [2, "Be brief."]);
  // An edit that changes nothing is not a new revision of the block or of the catalog.
  const settled = prompt.config.catalog_revision;
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "Be brief.", 2)] }))[0], 200);
  assert.deepEqual([tone().revision, prompt.config.catalog_revision], [2, settled]);
});

test("Fix B fixture: a save is refused in Core's order: the catalog's revision, the block mutations, the selection, the prompt's revision, then a block's", async () => {
  const api = sdkApiFixture(), prompt = builderSeed(api), ids = ["instructions", "tone", "account_context"];
  const everythingWrong = { prompt_block_ids: ["glossary", "tone"], block_mutations: [update("safety_rules", "Edited."), update("account_context", "Stale.", 1)], expected_revision: 1 };
  // 1. A stale catalog revision answers before anything else is looked at.
  assert.deepEqual(await put(api, prompt, { ...everythingWrong, expected_catalog_revision: "f".repeat(64) }), [409, JSON.stringify({ detail: "Prompt catalog revision conflict" })]);
  // 2. Then the block mutations: a managed block cannot be edited (400).
  let [status, detail] = await put(api, prompt, everythingWrong);
  assert.equal(status, 400);assert.match(detail, /Invalid prompt block mutation: Prompt block 'safety_rules' is managed and cannot be edited/);
  // 3. Then the selection: it may not go back to an earlier slot (400).
  [status, detail] = await put(api, prompt, { ...everythingWrong, block_mutations: [update("account_context", "Stale.", 1)] });
  assert.equal(status, 400);assert.match(detail, /Invalid prompt composition: prompt_block_ids cannot reorder blocks across locked slots/);
  // 4. Then the prompt's own revision (409), and 5. the block's (409).
  assert.deepEqual(await put(api, prompt, { ...everythingWrong, prompt_block_ids: ids, block_mutations: [update("account_context", "Stale.", 1)] }), [409, JSON.stringify({ detail: "Prompt configuration revision conflict" })]);
  assert.deepEqual(await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("account_context", "Stale.", 1)] }), [409, JSON.stringify({ detail: "Prompt block revision conflict" })]);
  assert.deepEqual([prompt.config.revision, prompt.blocks.find(block => block.id === "account_context")?.body], [7, "Pro plan."], "nothing was written by any refused save");
});

test("Fix B fixture: a prompt seeded for Instructions is held as Core holds one, and its saves are checked by Core's selection rule", async () => {
  const api = sdkApiFixture();
  const blocks = () => [instructionsBlock("Saved text"), wireBlock("tone", { label: "Tone" }), managedBlock("safety_rules", { label: "Safety rules" }), wireBlock("account_context", { label: "Account context" })];
  // A block that cannot be removed is in every prompt and never in the selection.
  const prompt = seedPrompt(api.state, specialistId, { blocks: blocks(), blockIds: ["instructions", "tone", "safety_rules"] });
  assert.deepEqual(prompt.config.prompt_block_ids, ["instructions", "tone"]);
  assert.deepEqual(prompt.config.effective_prompt_block_ids, ["instructions", "tone", "safety_rules"]);
  // Slots are Core's: the blocks before the fixed one share a slot, the block after it is in the next.
  assert.deepEqual(prompt.blocks.map(block => [block.id, block.slot_id]), [["instructions", "agent_instructions:0"], ["tone", "agent_instructions:0"], ["safety_rules", "agent_instructions:locked:safety_rules"], ["account_context", "agent_instructions:1"]]);
  // What P09's tests used to send: a managed ID in the selection. Core refuses it, and so does the fixture now.
  let [status, detail] = await put(api, prompt, { prompt_block_ids: ["instructions", "tone", "safety_rules"] });
  assert.equal(status, 400);assert.match(detail, /Invalid prompt composition: prompt_block_ids cannot include managed blocks: \['safety_rules'\]/);
  [status, detail] = await put(api, prompt, { prompt_block_ids: ["account_context", "tone"] });
  assert.equal(status, 400);assert.match(detail, /prompt_block_ids cannot reorder blocks across locked slots/);
  [status, detail] = await put(api, prompt, { prompt_block_ids: ["tone", "gone"] });
  assert.equal(status, 400);assert.match(detail, /prompt_block_ids reference unavailable blocks: \['gone'\]/);
  assert.equal((await put(api, prompt, { prompt_block_ids: ["tone", "instructions", "account_context"] }))[0], 200);
  assert.deepEqual(prompt.config.effective_prompt_block_ids, ["tone", "instructions", "safety_rules", "account_context"]);
  // A seed Core could not hold is a mistake in the test, said at once.
  assert.throws(() => seedPrompt(api.state, specialistId, { blocks: blocks(), blockIds: ["account_context", "tone"] }), /seedPrompt: Core would not hold this selection/);
  // The fixture's own unseeded prompt is checked too.
  const plain = sdkApiFixture(), own = plain.state.prompts.get(specialistId)!;
  [status, detail] = await put(plain, own, { prompt_block_ids: ["instructions", "unknown_block"] });
  assert.equal(status, 400);assert.match(detail, /prompt_block_ids reference unavailable blocks: \['unknown_block'\]/);
});

test("Fix B: a new or re-included instructions block is placed where Core lists it, so the save is never refused for crossing a fixed block", async () => {
  // Tone, then Safety rules (fixed in place). A created instructions block has no order: Core lists it after Safety rules, in the next slot.
  const api = sdkApiFixture();
  const prompt = seedPrompt(api.state, specialistId, { blocks: [wireBlock("tone", { label: "Tone" }), managedBlock("safety_rules", { label: "Safety rules" })], blockIds: ["tone"] });
  const list = { blocks: prompt.blocks } as unknown as AgentPromptBlocksList;
  assert.deepEqual(instructionsSlots(list).map(block => [block.id, block.slot_id]), [["tone", "agent_instructions:0"], ["safety_rules", "agent_instructions:locked:safety_rules"], ["instructions", "agent_instructions:1"]]);
  const none = instructionsFromPrompt({ config: prompt.config as never, blocks: list });
  assert.deepEqual(instructionsSavePayload(none, "First text", instructionsSlots(list))?.prompt_block_ids, ["tone", "instructions"]);
  // Within its own slot it still goes first.
  const shared = seedPrompt(api.state, specialistId, { blocks: [instructionsBlock("Old", { order: null as never }), wireBlock("tone", { label: "Tone", order: null as never }), wireBlock("zeta", { order: null as never })], blockIds: ["tone", "zeta"] });
  const sharedList = { blocks: shared.blocks } as unknown as AgentPromptBlocksList;
  assert.deepEqual(instructionsSavePayload(instructionsFromPrompt({ config: shared.config as never, blocks: sharedList }), "Back", instructionsSlots(sharedList))?.prompt_block_ids, ["instructions", "tone", "zeta"]);
  // End to end against the wire: the save Core's rule would have refused is accepted, and confirmed.
  seedPrompt(api.state, specialistId, { blocks: [wireBlock("tone", { label: "Tone" }), managedBlock("safety_rules", { label: "Safety rules" })], blockIds: ["tone"] });
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher });
  await repository.list(signal());await repository.detail(specialistId, signal());
  const detail = await repository.saveInstructions(specialistId, "First text").catch((error: unknown) => error);
  assert.equal(detail instanceof InstructionsSaveError ? detail.guidance : (detail as { instructions: string }).instructions, "First text");
  assert.deepEqual(api.calls.filter(call => call.method === "PUT").map(call => call.body.prompt_block_ids), [["tone", "instructions"]]);
  assert.deepEqual(api.state.prompts.get(specialistId)!.config.effective_prompt_block_ids, ["tone", "safety_rules", "instructions"]);
});

test("Fix B fixture: a stale catalog revision is refused on the next save, after any block change", async () => {
  const api = sdkApiFixture(), prompt = builderSeed(api), before = prompt.config.catalog_revision;
  nextCatalogRevision(prompt);
  assert.equal((await put(api, prompt, { prompt_block_ids: ["instructions", "tone"], expected_catalog_revision: before }))[0], 409);
  assert.deepEqual(prompt.config.prompt_block_ids, ["instructions", "tone", "account_context"]);
});

test("Fix B: a block's display name is Core's, derived from its ID the same way before and after it is saved", () => {
  // Core: `name.replace("_", " ").replace("-", " ").title()`. Python's title() starts a word after every non-letter.
  for (const [id, label] of [["walk_block", "Walk Block"], ["escalation_copy", "Escalation Copy"], ["tone_copy_2", "Tone Copy 2"], ["tone2b", "Tone2B"], ["a", "A"], ["x_1y", "X 1Y"], ["sign-off", "Sign Off"], ["instructions", "Instructions"]] as const) {
    assert.equal(coreLabel(id), label, `the fixture, ${id}`);
    assert.equal(blockLabel(id), label, `the app, ${id}`);
  }
});

test("Fix B: a block added again goes back to its place in its slot, and every such selection is one Core accepts", () => {
  const api = sdkApiFixture();
  const prompt = seedBuilderPrompt(api.state, specialistId, {
    blocks: [instructionsBlock("Saved text"), ...["a", "b", "c", "d"].map(id => builderBlock(id, "conversation_context")), requiredBlock("lock", "conversation_context"), ...["e", "f"].map(id => builderBlock(id, "conversation_context"))],
    blockIds: ["instructions", "a", "b", "c", "d", "e", "f"],
  });
  const saved = { blocks: prompt.blocks as unknown as PromptBlockCatalogItem[] };
  let draft: PromptComposition = { blockIds: [...prompt.config.prompt_block_ids], mutations: [] };
  const blocks = () => builderBlocks(saved, draft);
  const accepted = () => assert.equal(promptSelectionError(prompt.blocks, draft.blockIds), null, draft.blockIds.join(","));
  /** What the builder does on every change: remember the order, then leave out or add again. */
  let remembered: string[] = [];
  const set = (blockIds: string[]) => { remembered = rememberOrder(rememberOrder(remembered, draft.blockIds), blockIds);draft = { ...draft, blockIds };accepted(); };
  const out = (id: string) => set(removeBlock(draft, id).blockIds);
  const back = (id: string) => set(includeBlock(draft, id, blocks(), remembered).blockIds);
  // First, middle and last of a slot each return to where they were.
  for (const id of ["a", "c", "d", "e", "f"]) { out(id);back(id);assert.deepEqual(draft.blockIds, ["instructions", "a", "b", "c", "d", "e", "f"], id); }
  // Left out one after another, then back in any order: the original order again.
  for (const id of ["a", "b", "c", "d", "e", "f"]) out(id);
  assert.deepEqual(draft.blockIds, ["instructions"]);
  for (const id of ["d", "f", "b", "a", "e", "c"]) back(id);
  assert.deepEqual(draft.blockIds, ["instructions", "a", "b", "c", "d", "e", "f"]);
  // Its neighbours were moved meanwhile: it goes back after the block it used to follow, still inside its slot.
  out("d");
  set(["instructions", "c", "b", "a", "e", "f"]);
  back("d");
  assert.deepEqual(draft.blockIds, ["instructions", "c", "d", "b", "a", "e", "f"]);
  // Without a remembered place (another Edit), a block joins the end of its slot, never the next slot.
  draft = removeBlock(draft, "c");
  draft = includeBlock(draft, "c", blocks());accepted();
  assert.deepEqual(draft.blockIds, ["instructions", "d", "b", "a", "c", "e", "f"]);
  assert.deepEqual(includeBlock(draft, "c", blocks(), remembered), draft, "a block that is included is left where it is");
  assert.deepEqual(rememberOrder(["a", "b", "c"], ["c", "a"]), ["c", "a", "b"], "a block left out stays after the block it followed");
  assert.deepEqual(rememberOrder(["a", "b", "c"], ["a", "c"]), ["a", "b", "c"]);
  assert.deepEqual(rememberOrder([], ["x", "y"]), ["x", "y"]);
});

test("Fix B: a save says which new blocks it created without including them", () => {
  const create = (id: string) => ({ action: "create" as const, block_id: id, block_type: "static" as const, body: "x", description: "", message: "system" as const, mode: "cached" as const, scope: "conversation" as const, tags: [] });
  assert.deepEqual(createdNotIncluded({ blockIds: ["instructions", "kept_in"], mutations: [create("kept_in"), create("walk_block"), { action: "update", block_id: "tone", body: "y" }, create("tone_copy_2")] }), ["Walk Block", "Tone Copy 2"]);
  assert.equal(createdNotIncludedNote([]), "");
  assert.equal(createdNotIncludedNote(["Walk Block"]), "Walk Block was created and is in the block library, not in the prompt.");
  assert.equal(createdNotIncludedNote(["A", "B", "C"]), "A, B and C were created and are in the block library, not in the prompt.");
});

test("Fix B fixture: reset, an unchanged publish and the request model answer as Core does", async () => {
  const api = sdkApiFixture(), prompt = builderSeed(api), ids = ["instructions", "tone", "account_context"];
  const tone = () => prompt.blocks.find(block => block.id === "tone")!;
  // A reset needs this agent's own copy: a shared block has none (400), and a block the agent created has nothing to fall back to (400).
  let [status, detail] = await put(api, prompt, { prompt_block_ids: ids, block_mutations: [{ action: "reset", block_id: "tone", expected_revision: 6 }] });
  assert.equal(status, 400);assert.match(detail, /Invalid prompt block mutation: Prompt block 'tone' has no agent override to reset/);
  [status, detail] = await put(api, prompt, { prompt_block_ids: ids, block_mutations: [{ action: "reset", block_id: "account_context", expected_revision: 3 }] });
  assert.equal(status, 400);assert.match(detail, /has no shared baseline/);
  // After the agent's first edit there is a copy: a reset without its revision is a conflict; with it, the shared block shows through again, as it was.
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [{ ...update("tone", "Be direct."), tags: ["voice", "edited"] }] }))[0], 200);
  assert.deepEqual([tone().ownership, tone().revision, tone().body, tone().tags], ["agent", 1, "Be direct.", ["voice", "edited"]], "an update sets every field it carries");
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [{ action: "reset", block_id: "tone" }] }))[0], 409);
  assert.equal((await put(api, prompt, { prompt_block_ids: ids, block_mutations: [{ action: "reset", block_id: "tone", expected_revision: 1 }] }))[0], 200);
  assert.deepEqual([tone().ownership, tone().owner_agent_id, tone().revision, tone().body, tone().tags], ["tenant", null, 6, "Be warm.", []]);
  // A publish that changes neither a block nor the selection is not a new revision of the prompt; a new selection is.
  const revision = prompt.config.revision;
  assert.equal((await put(api, prompt, { prompt_block_ids: ids }))[0], 200);
  assert.equal(prompt.config.revision, revision);
  assert.equal((await put(api, prompt, { prompt_block_ids: ["instructions", "tone"] }))[0], 200);
  assert.equal(prompt.config.revision, revision + 1);
  // The request model answers before the endpoint looks at any revision: 422 even with a stale catalog revision.
  [status, detail] = await put(api, prompt, { prompt_block_ids: ids, block_mutations: [update("tone", "   ")], expected_catalog_revision: "f".repeat(64) });
  assert.equal(status, 422);assert.match(detail, /Prompt block body cannot be blank/);
});
