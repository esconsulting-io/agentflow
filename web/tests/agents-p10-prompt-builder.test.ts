// P10 · Prompt Builder: the composition logic and the repository's save rules. The browser spec
// (tests/browser/agent-create-edit/p10-prompt-builder.spec.ts) covers the behaviors end to end;
// this file covers what a browser cannot produce (an SDK without prompt support) and the edge
// cases of the pure functions.
import assert from "node:assert/strict";
import test from "node:test";
import type { AgentPromptBlocks as AgentPromptBlocksList, AgentPromptBlocks as AgentPromptConfig, PromptBlockCatalogItem } from "../src/lib/responses/prompts.ts";
import type { PromptConfigurationSaveOptions } from "../src/lib/responses/resources/agents.ts";
import { PromptBuilderLoadError, PromptBuilderSaveError, availableBlockId, blockMatches, builderBlocks, compilePreview, composeLanes, compositionDraft, compositionLimit, compositionReflects, compositionSavePayload, compositionSlice, deselectOptional, duplicateBlock, includeBlock, instructionsBlockLabel, laneFor, libraryBlocks, maxPromptBlocks, missingBlocks, onPromptCompositionSaved, promptBuilderMessages, removeBlock, reorderRun, savedComposition, sdkPromptBuilder } from "../src/lib/agents/prompt-builder.ts";
import type { PromptComposition, PromptCompositionSnapshot } from "../src/lib/agents/prompt-builder.ts";
import type { SdkAgentsContext } from "../src/lib/agents/sdk-context.ts";
import { promptSelectionError } from "./fixtures/sdk/prompt-rules.ts";
import p10 from "../src/lib/agents/scenes/p10.ts";
import { WriteRejectedError, WriteUnconfirmedError } from "../src/lib/agents/write-outcome.ts";

const catalogRevision = "a".repeat(64);
const capabilities = { can_edit: true, can_remove: true, can_reorder: true, can_duplicate: true, can_change_placement: true };
/** What a block must be for Core to put it in a lane (framework/prompts/catalog.py `prompt_block_lane`). */
const traits: Record<string, Record<string, unknown>> = {
  agent_instructions: { block_type: "static", type: "static", message: "system" },
  conversation_context: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "system" },
  user_turn_context: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "user" },
  reminders: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "user", tags: ["reminder"] },
};
const block = (id: string, lane: string, slotIndex: number, overrides: Record<string, unknown> = {}) => ({ id, name: id, label: id.split("_").map(part => part[0].toUpperCase() + part.slice(1)).join(" "), description: `${id} description`, body: `${id} body`, category: "", source_kind: "literal", ownership: "tenant", lane, slot_id: `${lane}:${slotIndex}`, slot_index: slotIndex, revision: 1, tags: [], mode: "cached", scope: "conversation", capabilities, ...traits[lane], ...overrides }) as unknown as PromptBlockCatalogItem;
/** An anchor: it cannot be removed or reordered, and Core gives it a slot of its own. */
const required = (id: string, lane: string, slotIndex: number, overrides: Record<string, unknown> = {}) => block(id, lane, slotIndex, { ownership: "framework", slot_id: `${lane}:locked:${id}`, capabilities: { can_edit: false, can_remove: false, can_reorder: false, can_duplicate: false, can_change_placement: false }, ...overrides });
const blocks = () => [
  block("instructions", "agent_instructions", 0, { label: "Instructions", ownership: "agent" }),
  block("tone", "conversation_context", 0, { category: "style", tags: ["voice"] }),
  block("account", "conversation_context", 0),
  block("escalation", "conversation_context", 0),
  required("safety", "conversation_context", 0),
  block("glossary", "conversation_context", 1),
  required("today", "user_turn_context", 0, { source_kind: "managed_runtime", body: null }),
  block("sign_off", "reminders", 0, { slot_id: "reminders:locked:sign_off", capabilities: { ...capabilities, can_reorder: false, can_duplicate: false } }),
];
const snapshot = (ids: string[], effective: string[] = [...ids, "safety", "today"]): PromptCompositionSnapshot => ({ revision: 7, catalogRevision, blockIds: ids, effectiveBlockIds: effective, blocks: blocks(), conflict: false });
const draft = (ids: string[], rest: Partial<PromptComposition> = {}): PromptComposition => ({ blockIds: ids, mutations: [], ...rest });
const laneIds = (saved: PromptCompositionSnapshot, value: PromptComposition) => Object.fromEntries(composeLanes(builderBlocks(saved, value), value, saved.effectiveBlockIds).map(lane => [lane.lane, lane.blocks.map(item => item.id)]));
const runs = (saved: PromptCompositionSnapshot, value: PromptComposition, lane: string) => composeLanes(builderBlocks(saved, value), value, saved.effectiveBlockIds).find(item => item.lane === lane)!.runs.map(run => `${run.kind}:${run.blocks.map(item => item.id).join(",")}`);

test("P10 composes the prompt order by lane and slot, with required blocks in their own place", () => {
  // The effective prompt orders by lane and slot: the first slot's selection, the required block that ends it, then the next slot.
  const saved = snapshot(["instructions", "tone", "account", "glossary"], ["instructions", "tone", "account", "safety", "glossary", "today"]);
  const value = savedComposition(saved);
  assert.deepEqual(laneIds(saved, value), { agent_instructions: ["instructions"], conversation_context: ["tone", "account", "safety", "glossary"], user_turn_context: ["today"] });
  // A lane with no block is left out; a selected block of a new slot goes after the slots the prompt already has.
  assert.deepEqual(laneIds(saved, draft(["instructions", "tone", "sign_off"])).reminders, ["sign_off"]);
  assert.deepEqual(laneIds(snapshot(["instructions", "tone"]), draft(["instructions", "tone", "glossary"])).conversation_context, ["tone", "safety", "glossary"]);
  // No effective IDs at all: selection by slot.
  assert.deepEqual(laneIds(snapshot(["tone", "glossary"], []), draft(["tone", "glossary"])).conversation_context, ["tone", "glossary"]);
  // A required block that the saved selection also lists is shown once.
  assert.deepEqual(laneIds(snapshot(["tone", "safety"], ["tone", "safety"]), draft(["tone", "safety"])).conversation_context, ["tone", "safety"]);
  // A selected ID repeated in the draft never breaks the order.
  assert.deepEqual(laneIds(saved, draft(["tone", "tone"])).conversation_context, ["tone", "safety"]);
  // A selected ID the catalog no longer has is known by a readable name, as a block that can only be removed.
  // It is not a library choice and is in no lane: it is listed apart.
  const withGone = draft(["tone", "old_block", "old_block"]), gone = builderBlocks(saved, withGone).filter(item => item.id === "old_block");
  assert.deepEqual(gone.map(item => [item.label, item.canRemove, item.canReorder, item.canDuplicate, item.body]), [["Old Block", true, false, false, null]]);
  assert.equal(laneIds(saved, draft(["tone", "old_block"])).agent_instructions, undefined);
  assert.deepEqual(missingBlocks(builderBlocks(saved, withGone), withGone).map(item => item.id), ["old_block"]);
  assert.equal(libraryBlocks(builderBlocks(saved, withGone)).some(item => item.id === "old_block"), false);
  assert.deepEqual(includeBlock(draft(["tone", "old_block"]), "glossary", builderBlocks(saved, draft(["tone", "old_block"]))).blockIds, ["tone", "glossary", "old_block"]);
  assert.deepEqual(removeBlock(draft(["tone", "old_block"]), "old_block").blockIds, ["tone"]);
  // Runs: blocks of one slot that can be reordered among themselves; everything else is fixed.
  assert.deepEqual(runs(saved, value, "conversation_context"), ["order:tone,account", "fixed:safety", "order:glossary"]);
  assert.deepEqual(runs(saved, draft(["sign_off"]), "reminders"), ["fixed:sign_off"]);
});

test("P10 lists only removable blocks in the library and searches name, description, category, type and tags", () => {
  const all = builderBlocks(snapshot(["instructions", "tone"]), draft(["instructions", "tone"]));
  // The instruction text is the Agent instructions field's: not a library choice, not removable, not duplicable.
  assert.deepEqual(libraryBlocks(all).map(item => item.id), ["tone", "account", "escalation", "glossary", "sign_off"]);
  const own = all.find(item => item.id === "instructions")!;
  assert.deepEqual([own.label, own.canRemove, own.canDuplicate, own.canReorder, own.instructions], [instructionsBlockLabel, false, false, true, true]);
  const tone = all.find(item => item.id === "tone")!;
  for (const query of ["ton", "TONE DESC", "style", "voice", "dynamic", "  tone  "]) assert.equal(blockMatches(tone, query), true, query);
  for (const query of ["static", "fixed text", "account", "zzz"]) assert.equal(blockMatches(tone, query), false, query);
  assert.equal(blockMatches(tone, ""), true);assert.equal(blockMatches(tone, "   "), true);
  // Kinds: a block the runtime fills in has no source; a framework block is managed.
  assert.deepEqual(all.filter(item => ["today", "safety", "tone"].includes(item.id)).map(item => [item.id, item.kind]), [["tone", "editable"], ["safety", "managed"], ["today", "runtime"]]);
});

test("P10 changes the draft locally: include, remove, deselect, duplicate and reorder", () => {
  const saved = snapshot(["instructions", "tone", "account"]), start = savedComposition(saved), all = builderBlocks(saved, start);
  // Include appends; including twice, or removing what is not there, changes nothing (the same object: no-op, never dirty).
  const added = includeBlock(start, "escalation", all);
  assert.deepEqual(added.blockIds, ["instructions", "tone", "account", "escalation"]);
  assert.equal(includeBlock(added, "escalation", all), added);assert.equal(removeBlock(start, "escalation"), start);
  // A block is included at its slot's place, whatever was chosen before it: Core accepts a selection only in slot order.
  const later = includeBlock(includeBlock(draft(["instructions"]), "sign_off", all), "glossary", all);
  assert.deepEqual(later.blockIds, ["instructions", "glossary", "sign_off"]);
  assert.deepEqual(includeBlock(later, "tone", all).blockIds, ["instructions", "tone", "glossary", "sign_off"]);
  assert.deepEqual(includeBlock(includeBlock(later, "tone", all), "account", all).blockIds, ["instructions", "tone", "account", "glossary", "sign_off"]);
  assert.deepEqual(includeBlock(draft(["tone"]), "instructions", all).blockIds, ["instructions", "tone"]);
  assert.deepEqual(removeBlock(added, "tone").blockIds, ["instructions", "account", "escalation"]);
  // Deselect all leaves the instructions (and anything else that cannot be removed).
  assert.deepEqual(deselectOptional(added, all).blockIds, ["instructions"]);
  assert.equal(deselectOptional(draft(["instructions"]), all).blockIds.length, 1);
  // Duplicate: the same text, description, type, placement and tags under an ID no block has.
  const copied = duplicateBlock(start, all.find(item => item.id === "tone")!, all, saved.blocks);
  assert.equal(copied.id, "tone_copy");
  assert.deepEqual(copied.draft.blockIds, ["instructions", "tone", "account", "tone_copy"]);
  assert.deepEqual(copied.draft.mutations, [{ action: "create", block_id: "tone_copy", block_type: "dynamic", body: "tone body", description: "tone description", message: "system", mode: "cached", scope: "conversation", tags: ["voice"] }]);
  // The copy is named as Core will name it once it is saved: from its ID. The draft holds no name of its own.
  assert.equal(builderBlocks(saved, copied.draft).find(item => item.id === "tone_copy")?.label, "Tone Copy");
  assert.equal("labels" in copied.draft, false);
  const again = duplicateBlock(copied.draft, all.find(item => item.id === "tone")!, builderBlocks(saved, copied.draft), saved.blocks);
  assert.deepEqual([again.id, builderBlocks(saved, again.draft).find(item => item.id === "tone_copy_2")?.label], ["tone_copy_2", "Tone Copy 2"]);
  // The staged copy is a block like any other, placed where Core will place it: the lane its type and message
  // give it, after every block that lane has, so in the lane's last slot.
  const staged = builderBlocks(saved, copied.draft).find(item => item.id === "tone_copy")!;
  assert.deepEqual([staged.label, staged.staged, staged.body, staged.lane, staged.slot, staged.canRemove], ["Tone Copy", true, "tone body", "conversation_context", "conversation_context:1", true]);
  assert.deepEqual(laneIds(saved, copied.draft).conversation_context, ["tone", "account", "safety", "tone_copy"]);
  // A copy of a block of the first slot still goes after a selected block of the last one.
  const withGlossary = includeBlock(start, "glossary", all);
  assert.deepEqual(duplicateBlock(withGlossary, all.find(item => item.id === "tone")!, all, saved.blocks).draft.blockIds, ["instructions", "tone", "account", "glossary", "tone_copy"]);
  assert.deepEqual([laneFor({ type: "static", message: "system", tags: [] }), laneFor({ type: "dynamic", message: "system", tags: ["reminder"] }), laneFor({ type: "static", message: "user", tags: [] }), laneFor({ type: "dynamic", message: "user", tags: ["reminder"] })], ["agent_instructions", "conversation_context", "user_turn_context", "reminders"]);
  // Removing a staged copy changes the selection only (P11, row config.agents.prompt.remove: "the blocks themselves stay in the library").
  assert.deepEqual(removeBlock(copied.draft, "tone_copy"), { ...copied.draft, blockIds: start.blockIds });
  // What cannot be copied is not copied.
  assert.equal(duplicateBlock(start, all.find(item => item.id === "sign_off")!, all, saved.blocks).id, null);
  assert.equal(duplicateBlock(start, all.find(item => item.id === "instructions")!, all, saved.blocks).id, null);
  assert.equal(availableBlockId("Tone Copy!", ["tone_copy", "tone_copy_2"]), "tone_copy_3");assert.equal(availableBlockId("  ", []), "prompt_block");
  // Reorder one run: only its blocks swap places; any other request is refused unchanged.
  const mixed = draft(["instructions", "tone", "account", "escalation", "glossary", "sign_off"]);
  assert.deepEqual(reorderRun(mixed, ["tone", "account", "escalation"], ["escalation", "tone", "account"], all).blockIds, ["instructions", "escalation", "tone", "account", "glossary", "sign_off"]);
  assert.equal(reorderRun(mixed, ["tone", "account"], ["tone", "account"], all), mixed, "the same order is no change");
  assert.equal(reorderRun(mixed, ["tone", "account"], ["tone", "glossary"], all), mixed, "a block of another run");
  assert.equal(reorderRun(mixed, ["tone", "account"], ["tone"], all), mixed);assert.equal(reorderRun(mixed, ["tone", "account"], ["tone", "tone"], all), mixed);
  assert.equal(reorderRun(mixed, ["tone", "glossary"], ["glossary", "tone"], all), mixed, "blocks of two slots never change places");
  const lone = draft(["tone"]);
  assert.equal(reorderRun(lone, ["tone", "account"], ["account", "tone"], all), lone, "a block that is not selected");
});

test("P10 builds the save and preview requests, and judges a confirming read exactly", () => {
  const saved = snapshot(["instructions", "tone"]);
  // No staged mutations: the key is left out. With them: sent as staged.
  assert.deepEqual(compositionSavePayload(saved, draft(["tone", "instructions"])), { prompt_block_ids: ["tone", "instructions"], expected_revision: 7, expected_catalog_revision: catalogRevision });
  const copy = duplicateBlock(savedComposition(saved), builderBlocks(saved, savedComposition(saved)).find(item => item.id === "tone")!, builderBlocks(saved, savedComposition(saved)), saved.blocks).draft;
  assert.deepEqual(compositionDraft(copy), { prompt_block_ids: ["instructions", "tone", "tone_copy"], block_mutations: copy.mutations });
  assert.equal("labels" in compositionSavePayload(saved, copy), false, "display names are never sent");
  // Reflected: exactly the IDs in order (duplicates and order count), every staged block present with its staged text.
  const read = (ids: string[], extra: PromptBlockCatalogItem[] = []) => ({ blockIds: ids, blocks: [...blocks(), ...extra] });
  assert.equal(compositionReflects(draft(["tone", "account"]), read(["tone", "account"])), true);
  assert.equal(compositionReflects(draft(["tone", "account"]), read(["account", "tone"])), false, "order");
  assert.equal(compositionReflects(draft(["tone", "tone"]), read(["tone"])), false, "duplicates");
  assert.equal(compositionReflects(draft(["tone"]), read(["tone", "account"])), false);
  assert.equal(compositionReflects(copy, read(["instructions", "tone", "tone_copy"])), false, "the staged block is not there");
  assert.equal(compositionReflects(copy, read(["instructions", "tone", "tone_copy"], [block("tone_copy", "conversation_context", 0, { body: "tone body" })])), true);
  assert.equal(compositionReflects(copy, read(["instructions", "tone", "tone_copy"], [block("tone_copy", "conversation_context", 0, { body: "other" })])), false, "other text");
  // The local preview: bodies in prompt order, blank ones left out, the instruction draft in place of its saved text.
  const lanes = composeLanes(builderBlocks(saved, savedComposition(saved)), savedComposition(saved), saved.effectiveBlockIds);
  assert.equal(compilePreview(lanes), "instructions body\n\ntone body\n\nsafety body");
  assert.equal(compilePreview(lanes, "Draft text"), "Draft text\n\ntone body\n\nsafety body");
  assert.equal(compilePreview(lanes, "  "), "tone body\n\nsafety body");
  // The SDK's limits are found before any request.
  const many = Array.from({ length: maxPromptBlocks + 1 }, (_, index) => `block_${index}`);
  assert.equal(compositionLimit(draft(many))?.reason, promptBuilderMessages.limit);
  assert.equal(compositionLimit(draft(many.slice(0, maxPromptBlocks))), null);
});

// ---- Core's own catalog rules, written out independently, to judge what the builder produces ---------
const laneOrder = ["agent_instructions", "conversation_context", "user_turn_context", "reminders"];
type Raw = { id: string; lane: string; order: number | null; reorder: boolean; remove: boolean; type: "static" | "dynamic"; message: "system" | "user"; tags: string[]; enabled?: boolean };
/** Core `build_prompt_block_catalog` + `assign_prompt_block_slots`: sort by lane, order (none = 10000), ID; anchors split a lane into slots. */
function coreCatalog(raw: Raw[]): PromptBlockCatalogItem[] {
  const sorted = [...raw].sort((a, b) => laneOrder.indexOf(a.lane) - laneOrder.indexOf(b.lane) || (a.order ?? 10_000) - (b.order ?? 10_000) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const next = new Map<string, number>();
  return sorted.map(item => {
    const index = next.get(item.lane) ?? 0;
    if (!item.reorder) next.set(item.lane, index + 1);
    return { id: item.id, name: item.id, label: item.id, description: "", body: `${item.id} body`, category: "", block_type: item.type, type: item.type, source_kind: "literal", ownership: "tenant", lane: item.lane, order: item.order, available: item.enabled ?? true, slot_id: item.reorder ? `${item.lane}:${index}` : `${item.lane}:locked:${item.id}`, slot_index: index, revision: 1, tags: item.tags, message: item.message, mode: "cached", scope: "conversation", capabilities: { can_edit: item.remove, can_remove: item.remove, can_reorder: item.reorder, can_duplicate: item.remove, can_change_placement: item.remove } } as unknown as PromptBlockCatalogItem;
  });
}
const laneTraits: Record<string, Pick<Raw, "type" | "message" | "tags">> = { agent_instructions: { type: "static", message: "system", tags: [] }, conversation_context: { type: "dynamic", message: "system", tags: [] }, user_turn_context: { type: "dynamic", message: "user", tags: [] }, reminders: { type: "dynamic", message: "user", tags: ["reminder"] } };
/** A deterministic random source, so a failure can be reproduced from its seed. */
function random(seed: number) { let state = seed >>> 0;return () => { state = (Math.imul(state, 1664525) + 1013904223) >>> 0;return state / 2 ** 32; }; }

test("P10 keeps every selection it can produce acceptable to Core, with blocks that have no order", () => {
  // Core's registered blocks, the locked ones included, have no `order`, and neither does a new block: a copy
  // sorts by ID among them and can belong to an earlier slot than the lane's last (review round 2, N1).
  const names = ["account", "background", "citations", "delegation", "escalation", "goal", "memory", "notes", "policy", "tone", "voice", "zeta"];
  for (let seed = 1; seed <= 300; seed++) {
    const next = random(seed), pick = <T,>(list: readonly T[]) => list[Math.floor(next() * list.length)];
    const raw: Raw[] = names.map(id => { const lane = pick(laneOrder), locked = next() < 0.3;return { id, lane, order: next() < 0.6 ? null : Math.floor(next() * 5) * 10, reorder: !locked, remove: !locked, ...laneTraits[lane] }; });
    const saved: PromptCompositionSnapshot = { revision: 7, catalogRevision, blockIds: [], effectiveBlockIds: [], blocks: coreCatalog(raw), conflict: false };
    let value = draft([]);
    const check = (step: string) => {
      // What Core would hold after the save: the catalog with every staged block created, sorted and slotted by Core's rules.
      const created: Raw[] = value.mutations.filter(mutation => mutation.action === "create").map(mutation => { const made = mutation as { block_id: string; block_type: "static" | "dynamic"; message: "system" | "user"; tags: string[] };return { id: made.block_id, lane: laneFor({ type: made.block_type, message: made.message, tags: made.tags }), order: null, reorder: true, remove: true, type: made.block_type, message: made.message, tags: made.tags }; });
      const refused = promptSelectionError(coreCatalog([...raw, ...created]), value.blockIds);
      assert.equal(refused, null, `seed ${seed}, after ${step}: ${refused?.detail} for ${JSON.stringify(value.blockIds)}`);
      // And the builder shows each staged block in the slot Core will give it.
      const after = new Map(coreCatalog([...raw, ...created]).map(block => [block.id, block.slot_id]));
      for (const block of builderBlocks(saved, value)) if (block.staged) assert.equal(block.slot, after.get(block.id), `seed ${seed}, after ${step}: the slot shown for ${block.id}`);
    };
    for (let step = 0; step < 14; step++) {
      const all = builderBlocks(saved, value), library = libraryBlocks(all), action = next();
      if (action < 0.45) { const block = pick(library);if (block) value = includeBlock(value, block.id, all); }
      else if (action < 0.7) { const chosen = all.filter(block => value.blockIds.includes(block.id) && block.canDuplicate);const block = pick(chosen);if (block) value = duplicateBlock(value, block, all, saved.blocks).draft; }
      else if (action < 0.85) { const id = pick(value.blockIds);if (id) value = removeBlock(value, id); }
      else {
        const runs = composeLanes(all, value, []).flatMap(lane => lane.runs).filter(run => run.kind === "order" && run.blocks.length > 1), run = pick(runs);
        if (run) { const ids = run.blocks.map(block => block.id);value = reorderRun(value, ids, [...ids].reverse(), all); }
      }
      check(`step ${step}`);
    }
  }
});

test("P10 places a copy by Core's rules: its lane from type, message and tags, its slot from where its ID sorts", () => {
  const raw: Raw[] = [
    { id: "tone", lane: "conversation_context", order: 10, reorder: true, remove: true, ...laneTraits.conversation_context },
    { id: "account", lane: "conversation_context", order: 20, reorder: true, remove: true, ...laneTraits.conversation_context },
    { id: "safety", lane: "conversation_context", order: null, reorder: false, remove: false, ...laneTraits.conversation_context },
    { id: "zeta", lane: "conversation_context", order: null, reorder: true, remove: true, ...laneTraits.conversation_context },
    { id: "orders", lane: "user_turn_context", order: 10, reorder: true, remove: true, ...laneTraits.user_turn_context },
    { id: "nudge", lane: "reminders", order: 10, reorder: true, remove: true, ...laneTraits.reminders },
    { id: "off", lane: "conversation_context", order: 30, reorder: true, remove: true, enabled: false, ...laneTraits.conversation_context },
  ];
  const saved: PromptCompositionSnapshot = { revision: 7, catalogRevision, blockIds: ["tone", "account", "zeta", "orders", "nudge"], effectiveBlockIds: [], blocks: coreCatalog(raw), conflict: false };
  const start = savedComposition(saved), all = builderBlocks(saved, start), of = (id: string) => all.find(block => block.id === id)!;
  const copy = (id: string, from = start) => { const result = duplicateBlock(from, builderBlocks(saved, from).find(block => block.id === id)!, builderBlocks(saved, from), saved.blocks);return { draft: result.draft, block: builderBlocks(saved, result.draft).find(block => block.id === result.id)! }; };
  // "account_copy" sorts before the order-less anchor "safety": first slot. "tone_copy" sorts after it: second slot.
  const early = copy("account");
  assert.deepEqual([early.block.lane, early.block.slot], ["conversation_context", "conversation_context:0"]);
  assert.deepEqual(early.draft.blockIds, ["tone", "account", "account_copy", "zeta", "orders", "nudge"]);
  const late = copy("tone", early.draft);
  assert.deepEqual([late.block.lane, late.block.slot], ["conversation_context", "conversation_context:1"]);
  assert.deepEqual(late.draft.blockIds, ["tone", "account", "account_copy", "zeta", "tone_copy", "orders", "nudge"]);
  // The lane follows the message and tags as well as the type: a user-message block's copy is not a conversation block,
  // and a reminder's copy is a reminder.
  assert.equal(copy("orders").block.lane, "user_turn_context");
  assert.equal(copy("nudge").block.lane, "reminders");
  assert.equal(of("tone").type, "dynamic");
  // A block that is turned off is not offered; selected, it is listed with the blocks that can only be removed, in no lane.
  assert.equal(libraryBlocks(all).some(block => block.id === "off"), false);
  const withOff = draft(["tone", "off"]), shown = builderBlocks(saved, withOff);
  assert.deepEqual(missingBlocks(shown, withOff).map(block => [block.id, block.disabled, block.missing]), [["off", true, false]]);
  assert.equal(composeLanes(shown, withOff, []).flatMap(lane => lane.blocks).some(block => block.id === "off"), false);
  assert.deepEqual(includeBlock(withOff, "zeta", shown).blockIds, ["tone", "zeta", "off"]);
});

// ---- The repository, against a fake SDK client ------------------------------------------------------
interface Wire { config: AgentPromptConfig; blocks: AgentPromptBlocksList; saves: PromptConfigurationSaveOptions[]; fail: { config?: unknown; blocks?: unknown; save?: unknown }; onSave?(): void }
function wire(ids: string[]): Wire {
  return { config: { prompt_block_ids: ids, effective_prompt_block_ids: [...ids, "safety", "today"], revision: 7, catalog_revision: catalogRevision } as unknown as AgentPromptConfig, blocks: { blocks: blocks(), catalog_revision: catalogRevision } as unknown as AgentPromptBlocksList, saves: [], fail: {} };
}
function repository(state: Wire, options: { prompts?: boolean } = {}) {
  const prompts = {
    async get() { if(state.fail.config)throw state.fail.config;if(state.fail.blocks)throw state.fail.blocks;return structuredClone({...state.config,...state.blocks}); },
    async update(_id: string, input: PromptConfigurationSaveOptions) {
      state.saves.push(input);
      if (state.fail.save) throw state.fail.save;
      state.onSave?.();
      state.config = { ...state.config, prompt_block_ids: [...input.prompt_block_ids], revision: state.config.revision + 1 };
      return state.config;
    },
    async preview(_id: string, input: { prompt_config:{prompt_block_ids: string[]} }) { return { rendered_blocks:[],system_prompt: `FULL ${input.prompt_config.prompt_block_ids.join(",")}` }; },
  };
  const client = { agents: options.prompts === false ? {} : { prompts } };
  const handle = { id: "sub", root: "root", sub: true, row: { editable: true, kind: "specialist" }, prompt: undefined as unknown };
  const context = {
    handles: new Map([["sub", handle]]),
    handle: () => handle,
    client: () => client,
    writer: () => ({ sdk: client, async send<T>(write: () => Promise<T>) { return write(); } }),
  } as unknown as SdkAgentsContext;
  return { repo: sdkPromptBuilder(context), handle };
}
const signal = () => new AbortController().signal;
const refusal = (status: number) => Object.assign(new Error("refused"), { status_code: status });

test("P10 says which read failed, and that the feature is unavailable when the SDK has no prompt resource", async () => {
  const state = wire(["instructions", "tone"]);
  await assert.rejects(repository(state, { prompts: false }).repo.loadPromptComposition("sub", signal()), (error: unknown) => error instanceof PromptBuilderLoadError && error.part === "unavailable");
  state.fail.blocks = refusal(503);
  await assert.rejects(repository(state).repo.loadPromptComposition("sub", signal()), (error: unknown) => error instanceof PromptBuilderLoadError && error.part === "settings" && error.status === 503);
  state.fail = { config: refusal(403), blocks: refusal(503) };
  await assert.rejects(repository(state).repo.loadPromptComposition("sub", signal()), (error: unknown) => error instanceof PromptBuilderLoadError && error.part === "settings" && error.status === 403);
  state.fail = {};
  const { repo } = repository(state);
  assert.equal(repo.promptCompositionSnapshot("sub"), null, "nothing is known before the first read");
  const loaded = await repo.loadPromptComposition("sub", signal());
  assert.deepEqual([loaded.revision, loaded.catalogRevision, loaded.blockIds, loaded.conflict], [7, catalogRevision, ["instructions", "tone"], false]);
  // A read that was aborted never becomes the baseline.
  const other = repository(wire(["tone"])), aborted = new AbortController();
  aborted.abort();
  await assert.rejects(other.repo.loadPromptComposition("sub", aborted.signal));
  assert.equal(other.repo.promptCompositionSnapshot("sub"), null);
  assert.equal(await repo.previewPromptDraft("sub", { prompt_block_ids: ["tone"] }, signal()), "FULL tone", "the full prompt stands in for an empty preview");
});

test("P10 saves against the revisions the draft started from and refuses a prompt that moved", async () => {
  const state = wire(["instructions", "tone"]), { repo } = repository(state);
  // Not loaded: nothing can be sent.
  assert.equal((await repo.checkPromptComposition("sub", draft(["tone"]), signal()))?.kind, "unloaded");
  await assert.rejects(repo.savePromptComposition("sub", draft(["tone"])), PromptBuilderSaveError);
  await repo.loadPromptComposition("sub", signal());
  // Unchanged prompt: the check passes; the save sends both revisions and adopts the confirming read.
  assert.equal(await repo.checkPromptComposition("sub", draft(["tone", "instructions"]), signal()), null);
  const saved = await repo.savePromptComposition("sub", draft(["tone", "instructions"]));
  assert.deepEqual(state.saves[0], { prompt_block_ids: ["tone", "instructions"], expected_revision: 7, expected_catalog_revision: catalogRevision });
  assert.deepEqual([saved.revision, saved.blockIds], [8, ["tone", "instructions"]]);
  // Someone else saves: the check finds it, and from then on nothing is sent until a reload.
  state.config = { ...state.config, revision: 9, prompt_block_ids: ["tone"] };
  assert.equal((await repo.checkPromptComposition("sub", draft(["instructions"]), signal()))?.kind, "conflict");
  assert.equal(repo.promptCompositionSnapshot("sub")?.conflict, true);
  await assert.rejects(repo.savePromptComposition("sub", draft(["instructions"])), (error: unknown) => error instanceof PromptBuilderSaveError && error.kind === "conflict" && error.message === promptBuilderMessages.conflict);
  assert.equal(state.saves.length, 1, "a conflict never reaches the wire");
  assert.equal(repo.adoptPromptComposition("sub")?.conflict, false, "with nothing unsaved, the latest read is where the next draft starts");
  // The catalog revision alone is enough.
  state.blocks = { ...state.blocks, catalog_revision: "b".repeat(64) } as AgentPromptBlocksList;
  assert.equal((await repo.checkPromptComposition("sub", draft(["instructions"]), signal()))?.kind, "conflict");
  const reloaded = await repo.loadPromptComposition("sub", signal());
  assert.deepEqual([reloaded.conflict, reloaded.revision, reloaded.catalogRevision], [false, 9, "b".repeat(64)]);
  // A check that cannot read refuses; too many blocks are refused before reading.
  state.fail.config = refusal(503);
  assert.equal((await repo.checkPromptComposition("sub", draft(["instructions"]), signal()))?.kind, "refresh");
  assert.equal((await repo.checkPromptComposition("sub", draft(Array.from({ length: 26 }, (_, index) => `b${index}`)), signal()))?.kind, "limit");
  state.fail = {};
  // The write is refused for its revisions (the prompt moved between check and write): a conflict. Any other refusal: named.
  state.fail.save = refusal(409);
  await assert.rejects(repo.savePromptComposition("sub", draft(["instructions"])), (error: unknown) => error instanceof PromptBuilderSaveError && error.kind === "conflict");
  await repo.loadPromptComposition("sub", signal());
  state.fail.save = refusal(422);
  await assert.rejects(repo.savePromptComposition("sub", draft(["instructions"])), (error: unknown) => error instanceof PromptBuilderSaveError && error.kind === "refused" && error.guidance === promptBuilderMessages.refused && error instanceof WriteRejectedError);
  state.fail.save = refusal(403);
  await assert.rejects(repo.savePromptComposition("sub", draft(["instructions"])), (error: unknown) => error instanceof PromptBuilderSaveError && error.guidance === promptBuilderMessages.forbidden);
  state.fail = {};
  // Accepted, but the confirming read fails: unconfirmed, never a rejection.
  state.onSave = () => { state.fail.config = refusal(503); };
  await assert.rejects(repo.savePromptComposition("sub", draft(["instructions"])), WriteUnconfirmedError);
  state.onSave = undefined;state.fail = {};
});

test("P10 settles an unconfirmed save from the next read: applied, not applied, or a conflict", async () => {
  const state = wire(["instructions", "tone"]), { repo, handle } = repository(state);
  assert.equal(repo.settlePromptComposition("sub", draft(["tone"])), null, "nothing loaded");
  await repo.loadPromptComposition("sub", signal());
  const sent = draft(["tone", "instructions"]);
  const read = (ids: string[], revision: number) => { handle.prompt = { config: { ...state.config, prompt_block_ids: ids, revision }, blocks: state.blocks, editable: null }; };
  // The read shows what was sent: it is the saved state, and the next save starts from its revision.
  read(["tone", "instructions"], 8);
  const applied = repo.settlePromptComposition("sub", sent)!;
  assert.deepEqual([applied.applied, applied.snapshot.revision, applied.snapshot.conflict], [true, 8, false]);
  // Not applied, and nothing moved: the draft can simply be sent again.
  read(["tone", "instructions"], 8);
  const kept = repo.settlePromptComposition("sub", draft(["instructions"]))!;
  assert.deepEqual([kept.applied, kept.snapshot.conflict, kept.snapshot.revision], [false, false, 8]);
  // Not applied, and the prompt moved: someone else saved it. That is a conflict, not a silent retry.
  read(["tone"], 9);
  const moved = repo.settlePromptComposition("sub", draft(["instructions"]))!;
  assert.deepEqual([moved.applied, moved.snapshot.conflict], [false, true]);
  repo.forgetPromptComposition("sub");
  assert.equal(repo.promptCompositionSnapshot("sub"), null);
});

test("P10's save step checks before any write, announces a confirmed save and maps what a read observed", async () => {
  const step = p10.save![0];
  assert.equal(step.domain, "builder");assert.equal(step.kind, "step");
  assert.equal(p10.sliceLabels?.[compositionSlice], "Prompt blocks");
  const value = draft(["tone"]), saved = snapshot(["tone"]);
  const input = (repository: object) => ({ agentId: "sub", drafts: { [compositionSlice]: value }, baselines: {}, repository, signal: signal() }) as never;
  // The check throws the typed error, so the refusal carries its kind and target.
  await assert.rejects(Promise.resolve(step.check!(input({ mode: "live", checkPromptComposition: async () => ({ kind: "conflict", reason: promptBuilderMessages.conflict }) }))), (error: unknown) => error instanceof PromptBuilderSaveError && error.kind === "conflict");
  assert.equal(await step.check!(input({ mode: "live", checkPromptComposition: async () => null })), undefined);
  assert.equal(await step.check!(input({ mode: "demo" })), undefined, "preview data has no prompt to check");
  if (step.kind !== "step") return;
  const run = (repository: object) => step.run({ ...input(repository) as object, fields: {}, equivalent: () => undefined, unsentSlices: [], confirmedSlices: () => ({}) } as never);
  const announced: string[] = [], stop = onPromptCompositionSaved(event => announced.push(event.agentId));
  assert.deepEqual(await run({ savePromptComposition: async () => saved }), { status: "confirmed", value: { [compositionSlice]: savedComposition(saved) } });
  assert.deepEqual(announced, ["sub"]);
  // A read that shows another composition becomes the baseline the draft is compared with.
  const observed = await run({ savePromptComposition: async () => { throw new WriteUnconfirmedError("different", { observed: { snapshot: snapshot(["account"]) } }); } });
  assert.equal(observed.status, "unconfirmed");
  assert.deepEqual((observed as { observed?: unknown }).observed, { [compositionSlice]: draft(["account"]) });
  // No answer: unconfirmed, with nothing observed. A refusal: rejected.
  assert.deepEqual([(await run({ savePromptComposition: async () => { throw new WriteUnconfirmedError(); } })).status, (await run({ savePromptComposition: async () => { throw new PromptBuilderSaveError({ kind: "refused", reason: "no" }); } })).status], ["unconfirmed", "rejected"]);
  assert.deepEqual(announced, ["sub"], "only a confirmed save is announced");
  stop();
});
