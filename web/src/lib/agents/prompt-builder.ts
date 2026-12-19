// Agent repository domain: Prompt Builder composition, block edits and draft previews. Owner: P10, then P11 (see docs/workflows/scenes/README.md).
//
// The builder's draft is one edit-session slice, "builder.composition": the ordered IDs of the
// selected blocks, and the block mutations staged for the next save (P10 stages a copy as a "create";
// P11 adds new blocks and text edits). The session gives it what every draft has: dirty state, the
// page's Save changes and Cancel, the leave dialog.
//
// A block's display name is Core's: the catalog's `label`, which Core derives from the block's ID
// (`blockLabel`). A block that is only staged is named by the same rule, so its name is the one it
// will have once it is saved.
//
// What a save needs besides the draft is kept here, per agent: the prompt read the draft started
// from (its revision, its catalog revision, its blocks). A save sends those revisions; if the saved
// prompt has moved since (another person saved it), the save is refused as a conflict and nothing is
// written until "Reload prompt blocks" takes the saved prompt as the draft. Nothing is rebased
// silently (registry row config.agents.prompt.save-conflict).
//
// The block with ID "instructions" is the agent's instruction text, which P09 owns: the builder
// shows it in the prompt order and may reorder it, but never removes, copies or edits it, so the
// two saves of one Save never disagree about it.
//
// P11 stages block mutations by changing the slice: a new block is a "create" (`stageNewBlock`), an
// edit of a saved block's text is an "update" carrying the block's revision when this agent owns it
// (`stageBlockText`). `builderBlocks` overlays them on the catalog, and the save, the preview and the
// confirming comparison (`compositionReflects`) carry them. A staged text Core would refuse (blank,
// too long, a template value it does not offer) is refused by the pre-save check, before anything is
// written (`compositionTextProblem`).
import type { DefinitionClient } from "./definition-client.ts";
import type { PromptBlockMutation, PromptConfigurationSaveOptions } from "../responses/resources/agents.ts";
import type { PromptBlockCreateMutation, PromptBlockUpdateMutation, PromptConfigurationDraft, PromptTemplateInput } from "@es-agentflow/sdk";
import type { PromptBlockCatalog as AgentPromptBlocksList, AgentPromptBlocks as AgentPromptConfig, PromptBlockCatalogItem } from "../responses/prompts.ts";
import { AgentOperationUnavailableError, operations } from "./errors.ts";
import { insertBySlot, moveAllowed } from "./prompt-slots.ts";
import type { SlottedBlock } from "./prompt-slots.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";
import { instructionsBlockId, instructionsOf, promptApi } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmRead } from "./write-outcome.ts";

/** The builder's draft slice in the edit session. */
export const compositionSlice = "builder.composition";
export interface PromptComposition {
  /** The selected blocks, in order. Blocks the prompt always includes are not listed; the prompt adds them. */
  blockIds: string[];
  /** Block changes staged for the next save, in the SDK's own shape. */
  mutations: PromptBlockMutation[];
}
declare module "./drafts.ts" {
  interface EditDrafts { "builder.composition": PromptComposition }
}

export type PromptLane = PromptBlockCatalogItem["lane"];
/** The lanes of a prompt, in the order they are sent (Xplor `PROMPT_BLOCK_LANES`). */
export const promptLanes: readonly { value: PromptLane; label: string; description: string }[] = [
  { value: "agent_instructions", label: "Agent instructions", description: "Identity, role, policies and response behavior." },
  { value: "conversation_context", label: "Conversation context", description: "Context resolved once for the conversation." },
  { value: "user_turn_context", label: "User-turn context", description: "Inputs resolved for each user message." },
  { value: "reminders", label: "Reminders", description: "Guidance added near the latest message." },
];
/**
 * The lanes as Prompt Builder names them. The first is "Role and policies" there (what its
 * description says it holds), because the agent's own block in it is called "Agent instructions": a
 * group and one of its rows must not share a name. Creation keeps `promptLanes`' labels.
 */
export const builderLanes: readonly { value: PromptLane; label: string; description: string }[] = promptLanes.map(lane => lane.value === "agent_instructions" ? { ...lane, label: "Role and policies" } : lane);
/** The SDK accepts at most this many block IDs, and this many mutations, in one draft. */
export const maxPromptBlocks = 25;

/** A block as the builder shows it: a catalog block with staged text, or a block staged for creation. */
export interface BuilderBlock {
  id: string;
  label: string;
  description: string;
  /** Its source text, or null when it has none. */
  body: string | null;
  lane: PromptLane;
  /** Blocks with the same lane and slot are peers: they can be ordered among themselves. */
  slot: string;
  slotIndex: number;
  category: string;
  type: "static" | "dynamic";
  tags: string[];
  /** "runtime": filled in when the agent runs. "managed": its source cannot be edited. "editable": its text can be edited (P11). */
  kind: "editable" | "managed" | "runtime";
  canRemove: boolean;
  canReorder: boolean;
  canDuplicate: boolean;
  /** The agent's instruction text, owned by the Agent instructions field. */
  instructions: boolean;
  /** Exists only as a staged "create": it is saved with the prompt. */
  staged: boolean;
  /** A saved block whose text has a staged change: the text shown is not saved yet. */
  edited: boolean;
  /** Selected, but the library no longer has it: it can only be removed. */
  missing: boolean;
  /** Turned off in the library. Core lists such a block and refuses a selection that includes it: it is not offered, and where it is still selected it can only be removed. */
  disabled: boolean;
  message: "system" | "user";
  mode: "cached" | "real_time";
  scope: "conversation" | "turn";
}
/** A saved prompt as the builder reads it. */
export interface PromptCompositionSnapshot {
  revision: number;
  catalogRevision: string;
  /** The saved selection, in order. */
  blockIds: string[];
  /** What the prompt actually includes: the selection and the blocks it always adds. */
  effectiveBlockIds: string[];
  blocks: PromptBlockCatalogItem[];
  /** True from the moment a save finds the saved prompt changed until `loadPromptComposition` succeeds. */
  conflict: boolean;
  /** The runtime values a dynamic template may use, as the block list returned them. */
  availableInputs?: PromptTemplateInput[];
}
export type PromptBuilderProblemKind = "conflict" | "refresh" | "refused" | "limit" | "unloaded";
export interface PromptBuilderProblem { kind: PromptBuilderProblemKind; reason: string; target?: { label: string; section: string; selector: string }; fields?: Record<string, { body: string; reason: string }> }
/** The control the page's save alert offers to go to. Present in Block Preview whenever the agent is being edited. */
export const promptBuilderTarget = { label: "Prompt Builder", section: "instructions", selector: "#p10-prompt-builder" } as const;
export const promptBuilderMessages = {
  /** Shown where Save was pressed. The builder states the conflict itself, beside Reload prompt blocks. */
  conflict: "The saved prompt changed after you opened Prompt Builder. Reload prompt blocks before saving.",
  refresh: "Couldn’t check the saved prompt, so nothing was written over it. Save again to retry.",
  refused: "AgentFlow didn’t accept the prompt blocks, so nothing was saved.",
  forbidden: "You don’t have permission to change this agent’s prompt blocks, so nothing was saved.",
  limit: `A prompt can include up to ${maxPromptBlocks} blocks. Remove some in Prompt Builder before saving.`,
  /** Said in the builder when one more block is chosen for a prompt that is full. */
  full: `A prompt can include up to ${maxPromptBlocks} blocks. Remove one to add another.`,
  staged: `One save can add or change up to ${maxPromptBlocks} blocks. Save, then continue.`,
  unloaded: "Prompt Builder’s changes couldn’t be prepared. Open Prompt Builder and try again.",
  unsaved: "This agent’s prompt has no saved revision yet, so its blocks can’t be saved here.",
} as const;
/** A save of the composition that was stopped before anything was written. `guidance` is shown on the page's save alert. */
export class PromptBuilderSaveError extends WriteRejectedError {
  readonly kind: PromptBuilderProblemKind;
  readonly guidance: string;
  readonly target?: PromptBuilderProblem["target"];
  /** Core refused a block's text: per block, the text that was sent and why, to say beside its field while it still holds that text. */
  readonly fields?: PromptBuilderProblem["fields"];
  constructor(problem: PromptBuilderProblem, options?: ErrorOptions) {
    super(problem.reason, options);
    this.name = "PromptBuilderSaveError";
    this.kind = problem.kind;this.guidance = problem.reason;
    if (problem.target) this.target = problem.target;
    if (problem.fields) this.fields = problem.fields;
  }
}
/** Why the builder could not load: which read failed, or that the SDK has no prompt support. */
export class PromptBuilderLoadError extends Error {
  readonly part: "settings" | "library" | "unavailable";
  readonly status: number | null;
  constructor(part: "settings" | "library" | "unavailable", cause?: unknown) {
    super(part === "unavailable" ? "Prompt support is unavailable." : `The prompt ${part} could not be read.`, { cause });
    this.name = "PromptBuilderLoadError";
    this.part = part;
    const code = (cause as { status_code?: unknown } | null)?.status_code;
    this.status = typeof code === "number" ? code : null;
  }
}

export interface PromptBuilderRepository {
  /**
   * SDK: `prompts.get_config` and `prompts.list_blocks` for the agent. The result becomes the prompt
   * the draft starts from, and ends a conflict. Rejects with PromptBuilderLoadError.
   */
  loadPromptComposition(id: string, signal: AbortSignal): Promise<PromptCompositionSnapshot>;
  /** The prompt the draft started from, without a request. Null before `loadPromptComposition`. */
  promptCompositionSnapshot(id: string): PromptCompositionSnapshot | null;
  /** Take the agent's most recent prompt read as the one the next draft starts from. Call only while the composition has no unsaved changes. Null before `loadPromptComposition`. */
  adoptPromptComposition(id: string): PromptCompositionSnapshot | null;
  /**
   * After a save whose outcome was never seen: judge the agent's most recent prompt read against the
   * draft that was sent. `applied` says the read shows it. If it does not and the prompt has moved,
   * that is a conflict. Null before `loadPromptComposition`.
   */
  settlePromptComposition(id: string, sent: PromptComposition): { applied: boolean; snapshot: PromptCompositionSnapshot } | null;
  /** Drop what was loaded for the agent (Edit ended): the next opening reads again. */
  forgetPromptComposition(id: string): void;
  /** The pre-save check: reads the prompt again and resolves the reason a save must not go ahead, or null. Writes nothing. */
  checkPromptComposition(id: string, draft: PromptComposition, signal: AbortSignal): Promise<PromptBuilderProblem | null>;
  /**
   * SDK: `prompts.save` with the ordered block IDs, the staged mutations and both expected revisions,
   * then a read that confirms. Rejects with PromptBuilderSaveError when nothing was written.
   */
  savePromptComposition(id: string, draft: PromptComposition): Promise<PromptCompositionSnapshot>;

  previewPromptDraft(id: string, draft: PromptConfigurationDraft, signal: AbortSignal): Promise<string>;
}
/** Every operation of PromptBuilderRepository. Keep it complete: the compiler rejects a missing name. */
export const promptBuilderOperations = operations<PromptBuilderRepository>()(["loadPromptComposition", "promptCompositionSnapshot", "adoptPromptComposition", "settlePromptComposition", "forgetPromptComposition", "checkPromptComposition", "savePromptComposition", "previewPromptDraft"]);

// ---- Pure composition logic ----------------------------------------------------------------------

/**
 * The app's one name for the agent's own instruction text: the heading and field on the Instructions
 * page, and this block in the builder. (In a sentence it is "the instructions".)
 */
export const instructionsBlockLabel = "Agent instructions";
/**
 * A block's display name as Core derives it from the block's ID (the Core checkout,
 * framework/prompts/catalog.py `prompt_block_catalog_item`:
 * `name.replace("_", " ").replace("-", " ").title()`). Core stores no other name: the SDK's create
 * mutation has no label, and the catalog's `label` is always this. Python's `title()` starts a word
 * at every letter that does not follow a letter, so "tone2b" is "Tone2B". Used for a block that is
 * only staged, so its name does not change when it is saved, and for an ID the catalog does not list.
 */
export const blockLabel = (id: string) => id.replace(/[_-]/g, " ").toLowerCase().replace(/(^|[^a-z])([a-z])/g, (_, before: string, letter: string) => before + letter.toUpperCase()).trim() || "Prompt block";
const slotOf = (lane: string, slotId: string | undefined, slotIndex: number) => slotId?.trim() ? slotId : `${lane}:${slotIndex}`;
/** The saved prompt as a draft: the saved selection and nothing staged. */
export const savedComposition = (saved: Pick<PromptCompositionSnapshot, "blockIds">): PromptComposition => ({ blockIds: [...saved.blockIds], mutations: [] });
function fromCatalog(block: PromptBlockCatalogItem): BuilderBlock {
  const own = block.id === instructionsBlockId;
  const kind = block.source_kind === "managed_runtime" ? "runtime" : !block.capabilities.can_edit || block.ownership === "framework" ? "managed" : "editable";
  return {
    id: block.id, label: own ? instructionsBlockLabel : block.label?.trim() || blockLabel(block.id), description: block.description ?? "", body: block.body ?? null,
    lane: block.lane, slot: slotOf(block.lane, block.slot_id, block.slot_index), slotIndex: block.slot_index, category: block.category ?? "", type: block.block_type, tags: [...block.tags ?? []], kind,
    // The instruction text is included, left out and edited by the Agent instructions field only.
    canRemove: block.capabilities.can_remove && !own, canReorder: block.capabilities.can_reorder, canDuplicate: block.capabilities.can_duplicate && !own && block.source_kind !== "managed_runtime",
    instructions: own, staged: false, edited: false, missing: false, disabled: block.available === false, message: block.message, mode: block.mode, scope: block.scope,
  };
}
/** Core `prompt_block_lane`: a block's lane follows from its type, message and tags. */
export function laneFor(block: { type: "static" | "dynamic"; message: "system" | "user"; tags: readonly string[] }): PromptLane {
  if (block.message === "system") return block.type === "static" ? "agent_instructions" : "conversation_context";
  return block.tags.includes("reminder") ? "reminders" : "user_turn_context";
}
/** Core lists a block without an `order` after the ordered ones of its lane (catalog.py: `order` null counts as 10000). */
const unordered = 10_000;
const laneRank = (lane: PromptLane) => promptLanes.findIndex(item => item.value === lane);
/** A block that exists only as a staged "create". Its place and slot are set by `builderBlocks`, which knows its neighbours. */
function fromCreate(mutation: PromptBlockCreateMutation): BuilderBlock {
  const lane = laneFor({ type: mutation.block_type, message: mutation.message, tags: mutation.tags });
  return {
    id: mutation.block_id, label: blockLabel(mutation.block_id), description: mutation.description, body: mutation.body, lane, slot: `${lane}:0`, slotIndex: 0, category: "", type: mutation.block_type, tags: [...mutation.tags], kind: "editable",
    canRemove: true, canReorder: true, canDuplicate: true, instructions: false, staged: true, edited: false, missing: false, disabled: false, message: mutation.message, mode: mutation.mode, scope: mutation.scope,
  };
}
/** A selected ID with no catalog block: named by a readable form of its ID, removable and nothing else. */
function missingBlock(id: string): BuilderBlock {
  return { id, label: blockLabel(id), description: "", body: null, lane: "agent_instructions", slot: `missing:${id}`, slotIndex: Number.MAX_SAFE_INTEGER, category: "", type: "static", tags: [], kind: "managed", canRemove: id !== instructionsBlockId, canReorder: false, canDuplicate: false, instructions: false, staged: false, edited: false, missing: true, disabled: false, message: "system", mode: "cached", scope: "conversation" };
}
/**
 * Every block the builder knows, in catalog order: the catalog with staged text laid over it, each
 * block staged for creation where Core will list it once saved, then the selected blocks the
 * library no longer has.
 *
 * Where Core will list a new block (framework/prompts/catalog.py `build_prompt_block_catalog`): the
 * catalog is sorted by lane, then `order` (none counts as 10000), then ID. A new block's lane
 * follows from its type, message and tags, and it has no `order` unless its mutation gives one, so
 * it sorts by ID among the other order-less blocks of its lane, which can put it before a block
 * that cannot be reordered, in an earlier slot than the lane's last. Its slot is its neighbours':
 * the slot of the reorderable block before it, or after it, between the same two anchors.
 */
export function builderBlocks(saved: Pick<PromptCompositionSnapshot, "blocks">, draft: PromptComposition): BuilderBlock[] {
  const bodies = new Map(draft.mutations.filter(mutation => mutation.action === "update" && typeof mutation.body === "string").map(mutation => [mutation.block_id, (mutation as { body: string }).body]));
  const known = new Set(saved.blocks.map(block => block.id));
  const staged = draft.mutations.filter((mutation): mutation is PromptBlockCreateMutation => mutation.action === "create" && !known.has(mutation.block_id));
  const created = new Set(staged.map(mutation => mutation.block_id));
  type Listed = { view: BuilderBlock; key: [number, number, string] };
  const listed: Listed[] = saved.blocks.map(block => { const view = fromCatalog(block), body = bodies.get(block.id);return { view: body === undefined ? view : { ...view, body, edited: true }, key: [laneRank(view.lane), block.order ?? unordered, block.id] }; });
  const after = (a: Listed["key"], b: Listed["key"]) => a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] > b[2];
  for (const mutation of staged) {
    const view = fromCreate(mutation), key: Listed["key"] = [laneRank(view.lane), mutation.order ?? unordered, mutation.block_id];
    const place = listed.findIndex(item => after(item.key, key));
    listed.splice(place < 0 ? listed.length : place, 0, { view, key });
  }
  // A staged block takes the slot of the stretch of reorderable blocks it landed in.
  const blocks = listed.map(item => item.view);
  blocks.forEach((block, index) => {
    if (!block.staged) return;
    const lane = blocks.filter(item => item.lane === block.lane), at = lane.indexOf(block);
    const neighbour = [lane[at - 1], lane.slice(at + 1).find(item => !item.staged || !item.canReorder)].find(item => item?.canReorder && !item.staged) ?? (lane[at - 1]?.staged ? lane[at - 1] : undefined);
    const anchors = lane.slice(0, at).filter(item => !item.canReorder).length;
    blocks[index] = neighbour && lane.slice(Math.min(at, lane.indexOf(neighbour)), Math.max(at, lane.indexOf(neighbour))).every(item => item.canReorder)
      ? { ...block, slot: neighbour.slot, slotIndex: neighbour.slotIndex } : { ...block, slot: `${block.lane}:${anchors}`, slotIndex: anchors };
  });
  return [
    ...blocks,
    // A selected block the library no longer has (deleted elsewhere) is still shown, so it can be seen and left out: a save that lists it would be refused.
    ...draft.blockIds.filter((id, index, ids) => !known.has(id) && !created.has(id) && ids.indexOf(id) === index).map(missingBlock),
  ];
}
/** The blocks a person can include or leave out: the library's choices. A block the library no longer has is not one. */
export const libraryBlocks = (blocks: readonly BuilderBlock[]) => blocks.filter(block => block.canRemove && !block.missing && !block.disabled);
/** Selected blocks the prompt can no longer include: the library no longer has them, or has turned them off. They are in no lane; they can only be removed. */
export const missingBlocks = (blocks: readonly BuilderBlock[], draft: Pick<PromptComposition, "blockIds">) => blocks.filter(block => (block.missing || block.disabled) && draft.blockIds.includes(block.id));
/** Library search: name, description, category, block type and tags (Xplor `promptBlockMatchesQuery`). */
export function blockMatches(block: BuilderBlock, query: string): boolean {
  const wanted = query.trim().toLowerCase();
  if (!wanted) return true;
  return [block.label, block.description, block.category, block.type, block.type === "static" ? "Fixed text" : "Dynamic", ...block.tags].some(value => value.toLowerCase().includes(wanted));
}

export interface LaneRun {
  /** "order": blocks that can be reordered among themselves. "fixed": one block whose place cannot change. */
  kind: "order" | "fixed";
  blocks: BuilderBlock[];
}
export interface ComposedLane { lane: PromptLane; label: string; description: string; blocks: BuilderBlock[]; runs: LaneRun[] }
/**
 * The prompt order: for each lane, the selected blocks by slot, with every block the prompt always
 * includes in its own place (Xplor `composePromptBlockLanes`). Lanes with no block are left out.
 * A run is a stretch of selected, reorderable blocks of one slot; everything else is fixed.
 */
export function composeLanes(blocks: readonly BuilderBlock[], draft: Pick<PromptComposition, "blockIds">, effectiveBlockIds: readonly string[]): ComposedLane[] {
  const byId = new Map(blocks.map(block => [block.id, block]));
  const selectedIds = new Set(draft.blockIds);
  const selected = draft.blockIds.filter((id, index, ids) => ids.indexOf(id) === index).map(id => byId.get(id)).filter((block): block is BuilderBlock => block !== undefined && !block.missing && !block.disabled);
  return builderLanes.map(({ value: lane, label, description }) => {
    const effective = effectiveBlockIds.map(id => byId.get(id)).filter((block): block is BuilderBlock => block !== undefined && block.lane === lane && !block.disabled);
    const bySlot = new Map<number, BuilderBlock[]>();
    for (const block of selected) if (block.lane === lane) bySlot.set(block.slotIndex, [...bySlot.get(block.slotIndex) ?? [], block]);
    const emitted = new Set<number>(), composed: BuilderBlock[] = [];
    for (const block of effective) {
      if (!emitted.has(block.slotIndex)) { composed.push(...bySlot.get(block.slotIndex) ?? []);emitted.add(block.slotIndex); }
      // Always included, and not part of the selection: it keeps its own place.
      // (The instruction text is not removable here either, but it is in the prompt only while it is selected.)
      if (!block.canRemove && !block.instructions && !selectedIds.has(block.id)) composed.push(block);
    }
    for (const [slotIndex, group] of [...bySlot].sort(([left], [right]) => left - right)) if (!emitted.has(slotIndex)) composed.push(...group);
    const runs: LaneRun[] = [];
    for (const block of composed) {
      const movable = selectedIds.has(block.id) && block.canReorder, last = runs.at(-1);
      if (movable && last?.kind === "order" && last.blocks[0].slot === block.slot) last.blocks.push(block);
      else runs.push({ kind: movable ? "order" : "fixed", blocks: [block] });
    }
    return { lane, label, description, blocks: composed, runs };
  }).filter(lane => lane.blocks.length > 0);
}
/** The text the builder can assemble itself: the bodies of the composed blocks, in order (Xplor `compilePromptPreview`). `instructions` replaces the instruction block's saved text. */
export function compilePreview(lanes: readonly ComposedLane[], instructions?: string): string {
  return lanes.flatMap(lane => lane.blocks).map(block => block.instructions && instructions !== undefined ? instructions : block.body ?? "").filter(body => body.trim()).join("\n\n");
}
const same = (a: PromptComposition, b: PromptComposition) => JSON.stringify([a.blockIds, a.mutations]) === JSON.stringify([b.blockIds, b.mutations]);
/**
 * The blocks as the shared slot rules read them (./prompt-slots.ts): `{ id, slot_id }` in catalog
 * order, which is the order `builderBlocks` gives. A block the prompt can no longer include is left
 * out, so it counts as unlisted and stays last.
 */
function slotted(blocks: readonly BuilderBlock[]): SlottedBlock[] {
  return blocks.filter(block => !block.missing && !block.disabled).map(block => ({ id: block.id, slot_id: block.slot }));
}

export function includeBlock(draft: PromptComposition, id: string, blocks: readonly BuilderBlock[], remembered?: readonly string[]): PromptComposition {
  if (draft.blockIds.includes(id)) return draft;
  const catalog = slotted(blocks), slot = catalog.find(block => block.id === id)?.slot_id;
  const mates = slot === undefined ? [] : draft.blockIds.filter(item => catalog.some(block => block.id === item && block.slot_id === slot));
  const known = remembered?.indexOf(id) ?? -1;
  if (known < 0 || !mates.length) return { ...draft, blockIds: insertBySlot(catalog, draft.blockIds, id) };
  const anchor = remembered!.slice(0, known).reverse().find(item => mates.includes(item)), blockIds = [...draft.blockIds];
  blockIds.splice(anchor === undefined ? blockIds.indexOf(mates[0]) : blockIds.indexOf(anchor) + 1, 0, id);
  return { ...draft, blockIds };
}
/**
 * The order of every block that has been selected during an Edit: the current selection, with each
 * block that was left out kept right after the block it followed. Call it with every new selection;
 * `includeBlock` then puts a block that is added again back in its place.
 */
export function rememberOrder(remembered: readonly string[], blockIds: readonly string[]): string[] {
  const order = [...blockIds];
  remembered.forEach((id, index) => {
    if (order.includes(id)) return;
    // Earlier blocks that were left out are already back in `order`, so a run of them keeps its own order.
    const previous = remembered.slice(0, index).reverse().find(item => order.includes(item));
    order.splice(previous === undefined ? 0 : order.indexOf(previous) + 1, 0, id);
  });
  return order;
}
/**
 * Leave a block out of the prompt. Only the selection changes: the block stays in the library, and
 * so does whatever is staged for it (registry row config.agents.prompt.remove; Xplor's
 * `onRemoveBlock` filters the selection and leaves `blockMutations` alone). A block staged for
 * creation is still listed, unticked, and a staged change to a block's text is kept, so nothing
 * typed is lost by unticking; ticking it again brings it back as it was. The page's Save submits
 * every staged mutation (row config.agents.prompt.save), and its Cancel discards them.
 */
export function removeBlock(draft: PromptComposition, id: string): PromptComposition {
  return draft.blockIds.includes(id) ? { ...draft, blockIds: draft.blockIds.filter(item => item !== id) } : draft;
}
/** Leave out every block that can be left out. Required blocks and the instructions stay. */
export function deselectOptional(draft: PromptComposition, blocks: readonly BuilderBlock[]): PromptComposition {
  const optional = new Set(libraryBlocks(blocks).map(block => block.id));
  return draft.blockIds.filter(id => optional.has(id)).reduce(removeBlock, draft);
}
/** An ID no block has: `<id>_copy`, then `<id>_copy_2` … (Xplor `uniquePromptBlockId`). */
export function availableBlockId(name: string, taken: readonly string[]): string {
  const base = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 120) || "prompt_block";
  if (!taken.includes(base)) return base;
  let suffix = 2;
  while (taken.includes(`${base}_${suffix}`)) suffix++;
  return `${base}_${suffix}`;
}
/**
 * Stage a copy of a block and include it: the same text, description, type, placement and tags
 * under an ID no block has. Returns the draft unchanged (and no ID) when the block cannot be copied.
 */
export function duplicateBlock(draft: PromptComposition, block: BuilderBlock, blocks: readonly BuilderBlock[], catalog: readonly PromptBlockCatalogItem[]): { draft: PromptComposition; id: string | null } {
  if (!block.canDuplicate || draft.mutations.length >= maxPromptBlocks) return { draft, id: null };
  const id = availableBlockId(`${block.id}_copy`, blocks.map(item => item.id));
  const mutation: PromptBlockCreateMutation = { action: "create", block_id: id, block_type: block.type, body: block.body ?? "", description: block.description || block.label, message: block.message, mode: block.mode, scope: block.scope, tags: [...block.tags] };
  // Staged first, so the copy is a block with a place in the catalog and a slot; then included at that slot's place.
  const staged: PromptComposition = { blockIds: draft.blockIds, mutations: [...draft.mutations, mutation] };
  return { draft: includeBlock(staged, id, builderBlocks({ blocks: [...catalog] }, staged)), id };
}
/**
 * Apply a new order of one run. `order` must be the run's own blocks, rearranged, and every one of
 * them must be allowed to change places with the others (`moveAllowed`: one slot); anything else
 * leaves the draft unchanged. Only those blocks swap places in the selection.
 */
export function reorderRun(draft: PromptComposition, run: readonly string[], order: readonly string[], blocks: readonly BuilderBlock[]): PromptComposition {
  if (run.length !== order.length || new Set(order).size !== order.length || !order.every(id => run.includes(id)) || !run.every(id => draft.blockIds.includes(id))) return draft;
  const catalog = slotted(blocks), first = draft.blockIds.indexOf(run[0]);
  if (!run.every(id => moveAllowed(catalog, draft.blockIds, first, draft.blockIds.indexOf(id)))) return draft;
  const places = draft.blockIds.map((id, index) => run.includes(id) ? index : -1).filter(index => index >= 0);
  const blockIds = [...draft.blockIds];
  places.forEach((place, index) => { blockIds[place] = order[index]; });
  return blockIds.every((id, index) => id === draft.blockIds[index]) ? draft : { ...draft, blockIds };
}
/** True when two drafts are the same composition (for "did anything change"). */
export const sameComposition = same;
/** The request body of a draft: the ordered IDs, and the staged mutations when there are any. */
export function compositionDraft(draft: Pick<PromptComposition, "blockIds" | "mutations">): PromptConfigurationDraft {
  return { prompt_block_ids: [...draft.blockIds], ...(draft.mutations.length ? { block_mutations: draft.mutations.map(mutation => ({ ...mutation })) } : {}) };
}
/** The `prompts.save` request for a draft, against the prompt it started from (Xplor `AFPromptSettingsPanel` save). */
export function compositionSavePayload(base: Pick<PromptCompositionSnapshot, "revision" | "catalogRevision">, draft: PromptComposition): PromptConfigurationSaveOptions {
  return { ...compositionDraft(draft), expected_revision: base.revision, expected_catalog_revision: base.catalogRevision };
}
/**
 * True when a prompt read shows what `sent` asked for: exactly its block IDs, in order, with every
 * staged block present and holding the staged text. A draft with no difference from the read is reflected too.
 */
export function compositionReflects(sent: PromptComposition, read: Pick<PromptCompositionSnapshot, "blockIds" | "blocks">): boolean {
  if (sent.blockIds.length !== read.blockIds.length || sent.blockIds.some((id, index) => id !== read.blockIds[index])) return false;
  const byId = new Map(read.blocks.map(block => [block.id, block]));
  return sent.mutations.every(mutation => {
    const block = byId.get(mutation.block_id);
    if (!block) return false;
    return mutation.action === "reset" || typeof mutation.body !== "string" || block.body === mutation.body;
  });
}
/** Why a draft cannot be sent as it is, before any request: the SDK's own limits. */
export function compositionLimit(draft: PromptComposition): PromptBuilderProblem | null {
  if (draft.blockIds.length > maxPromptBlocks) return { kind: "limit", reason: promptBuilderMessages.limit, target: { ...promptBuilderTarget } };
  if (draft.mutations.length > maxPromptBlocks) return { kind: "limit", reason: promptBuilderMessages.staged, target: { ...promptBuilderTarget } };
  return null;
}

// ---- P11: a new block, and the text of an existing one ------------------------------------------

/**
 * Core's limits (the Core checkout, app/endpoints/shared.py and framework/prompts/user_templates.py):
 * a block ID is at most 128 characters, a description 1,024, a block's text 64,000, and a dynamic
 * template 32,768.
 */
export const blockLimits = { id: 128, description: 1024, body: 64_000, template: 32_768 } as const;
/** Names Core keeps for its own context envelopes (block_registry.py): a block cannot take one. */
const reservedBlockIds = ["request_context", "system_reminders", "system_events"];
const count = (value: number) => value.toLocaleString("en-US");
export const blockMessages = {
  idHelp: "Must be unique. Start with a lowercase letter, then use lowercase letters, numbers or underscores.",
  idBlank: "Enter a block ID.",
  idFormat: "Start with a lowercase letter, then use only lowercase letters, numbers or underscores.",
  idTaken: "A block with this ID already exists. Enter a different ID.",
  textRequired: "Add the prompt text this block provides.",
  textTooLong: `Prompt text can be up to ${count(blockLimits.body)} characters.`,
  templateTooLong: `A dynamic template can be up to ${count(blockLimits.template)} characters.`,
  unknownValue: (placeholder: string) => `${placeholder} isn’t an available value.`,
  templateSyntax: "A template can use only plain values, such as {{ user_name }}.",
  templateSyntaxNoValues: "A template can use only plain values in double braces.",
  /** Core answered that a template does not parse. */
  templateUnreadable: "AgentFlow couldn’t read this template. Check that every value is plain and closed, as in {{ user_name }}.",
} as const;
/** The new-block form: an independent draft until Add to prompt stages it. */
export interface NewBlockForm {
  id: string;
  description: string;
  body: string;
  type: "static" | "dynamic";
  scope: "conversation" | "turn";
  message: "system" | "user";
  mode: "cached" | "real_time";
}
/** A fresh form: blank, Fixed text, system / cached / conversation. */
export const emptyNewBlock = (): NewBlockForm => ({ id: "", description: "", body: "", type: "static", scope: "conversation", message: "system", mode: "cached" });
/** True once the form holds anything a fresh one does not. */
export function newBlockDirty(form: NewBlockForm): boolean {
  const fresh = emptyNewBlock();
  return (Object.keys(fresh) as (keyof NewBlockForm)[]).some(key => form[key] !== fresh[key]);
}
/** Fixed text is always system, cached, conversation; Dynamic starts from the same and offers the rest. */
export const withBlockType = (form: NewBlockForm, type: NewBlockForm["type"]): NewBlockForm => form.type === type ? form : { ...form, type, scope: "conversation", message: "system", mode: "cached" };
/** Conversation context is system and cached until Advanced changes it; Every user turn is user and real time. */
export const withBlockScope = (form: NewBlockForm, scope: NewBlockForm["scope"]): NewBlockForm => form.type !== "dynamic" || form.scope === scope ? form : { ...form, scope, message: scope === "turn" ? "user" : "system", mode: scope === "turn" ? "real_time" : "cached" };
/** Placement and Resolution are choices of a dynamic Conversation context block only. */
export const withBlockPlacement = (form: NewBlockForm, message: NewBlockForm["message"]): NewBlockForm => form.type === "dynamic" && form.scope === "conversation" ? { ...form, message } : form;
export const withBlockMode = (form: NewBlockForm, mode: NewBlockForm["mode"]): NewBlockForm => form.type === "dynamic" && form.scope === "conversation" ? { ...form, mode } : form;
/** Why an ID cannot be a new block's, or null. `taken` is every ID the draft knows: the catalog's and the staged ones. */
export function blockIdProblem(id: string, taken: readonly string[]): string | null {
  if (!id) return blockMessages.idBlank;
  if (id.length > blockLimits.id || !/^[a-z][a-z0-9_]*$/.test(id)) return blockMessages.idFormat;
  return taken.includes(id) || reservedBlockIds.includes(id) ? blockMessages.idTaken : null;
}
/**
 * What can be told about a dynamic template without Core. Core parses it with Jinja and allows text,
 * comments, `{% raw %}` and output of a plain name or a constant only
 * (framework/prompts/user_templates.py `validate_user_prompt_template`). This never refuses a
 * template Core accepts: `invalid` is true only for what Core certainly refuses, which is an
 * opened `{{`, `{%` or `{#` that is never closed, a tag other than raw, an empty `{{ }}`, and a
 * `{{ … }}` holding a filter, attribute access, a call, a subscript or list, `~`, or a brace.
 * Anything else (text with a lone `}}`, `%}` or `#}`, a string or number, whitespace control,
 * parentheses, other expressions) is left to Core, whose answer is shown beside the field.
 * `names` are the plain values the template outputs, once each, outside comments and raw text;
 * Jinja's constants are not names. `plain` is true when every `{{ … }}` holds nothing but one name,
 * constant, number or string: a template the page can be sure Core parses (its names still have to
 * be ones Core offers). Anything Core alone can judge makes it false.
 */
export function scanTemplate(body: string): { invalid: boolean; names: string[]; plain: boolean } {
  const names: string[] = [], refused = { invalid: true, names, plain: false };
  let plain = true;
  const constants = ["true", "false", "none", "True", "False", "None"];
  let at = 0;
  while (at < body.length) {
    const found = body.slice(at).search(/\{[{%#]/);
    if (found < 0) break;
    const start = at + found, kind = body[start + 1];
    if (kind === "#") {
      const end = body.indexOf("#}", start + 2);
      if (end < 0) return refused;
      at = end + 2;continue;
    }
    if (kind === "%") {
      const end = body.indexOf("%}", start + 2);
      if (end < 0) return refused;
      if (body.slice(start + 2, end).replace(/^[-+]/, "").replace(/-$/, "").trim() !== "raw") return refused;
      const close = /\{%[-+]?\s*endraw\s*-?%\}/g;
      close.lastIndex = end + 2;
      const closed = close.exec(body);
      if (!closed) return refused;
      at = closed.index + closed[0].length;continue;
    }
    // An expression ends at the first `}}` outside a string; the strings themselves are not judged.
    let code = "", quote = "", end = -1;
    for (let index = start + 2; index < body.length; index++) {
      const character = body[index];
      if (quote) { if (character === "\\") index++;else if (character === quote) { quote = "";code += '""'; } continue; }
      if (character === "'" || character === '"') { quote = character;continue; }
      if (character === "}" && body[index + 1] === "}") { end = index;break; }
      code += character;
    }
    if (end < 0) return refused;
    const expression = code.replace(/^[-+]/, "").replace(/-$/, "").trim();
    if (!expression || /[{|[~]/.test(expression) || /[A-Za-z_0-9)\]"]\s*\.\s*[A-Za-z_]/.test(expression) || /[A-Za-z_][A-Za-z0-9_]*\s*\(/.test(expression)) return refused;
    if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(expression) && !constants.includes(expression) && !names.includes(expression)) names.push(expression);
    if (!/^([A-Za-z_][A-Za-z0-9_]*|""|\d+(\.\d+)?)$/.test(expression) || code.trim() !== expression) plain = false;
    at = end + 2;
  }
  return { invalid: false, names, plain };
}
/**
 * Why a block's text cannot be saved, or null: blank, longer than Core accepts, or (a dynamic
 * template) a value AgentFlow does not offer. With no values listed, references are not judged.
 */
export function blockTextProblem(body: string, type: "static" | "dynamic", inputs: readonly Pick<PromptTemplateInput, "name">[] = []): string | null {
  if (!body.trim()) return blockMessages.textRequired;
  if (body.length > blockLimits.body) return blockMessages.textTooLong;
  if (type !== "dynamic") return null;
  if (body.length > blockLimits.template) return blockMessages.templateTooLong;
  const template = scanTemplate(body);
  if (template.invalid) return inputs.length ? blockMessages.templateSyntax : blockMessages.templateSyntaxNoValues;
  const known = new Set(inputs.map(input => input.name)), unknown = inputs.length ? template.names.find(name => !known.has(name)) : undefined;
  return unknown === undefined ? null : blockMessages.unknownValue(`{{ ${unknown} }}`);
}
/** What Add to prompt would refuse, per field. */
export function newBlockProblems(form: NewBlockForm, taken: readonly string[], inputs: readonly Pick<PromptTemplateInput, "name">[] = []): { id: string | null; body: string | null } {
  return { id: blockIdProblem(form.id, taken), body: blockTextProblem(form.body, form.type, inputs) };
}
/** The `create` mutation of a form. The description is trimmed; the text is kept exactly as written. */
export function newBlockMutation(form: NewBlockForm): PromptBlockCreateMutation {
  const dynamic = form.type === "dynamic";
  return { action: "create", block_id: form.id, block_type: form.type, body: form.body, description: form.description.trim(), message: dynamic ? form.message : "system", mode: dynamic ? form.mode : "cached", scope: dynamic ? form.scope : "conversation", tags: [] };
}
/**
 * Add to prompt: stage the form's block and include it at its slot's place. `refused` is the reason
 * the draft takes no more (a full prompt, or as many staged changes as one save may carry); the
 * form's own problems are the caller's to check first (`newBlockProblems`).
 */
export function stageNewBlock(draft: PromptComposition, form: NewBlockForm, catalog: readonly PromptBlockCatalogItem[]): { draft: PromptComposition; refused: null } | { draft: null; refused: string } {
  if (draft.blockIds.length >= maxPromptBlocks) return { draft: null, refused: promptBuilderMessages.full };
  if (draft.mutations.length >= maxPromptBlocks) return { draft: null, refused: promptBuilderMessages.staged };
  const staged: PromptComposition = { ...draft, mutations: [...draft.mutations, newBlockMutation(form)] };
  return { draft: includeBlock(staged, form.id, builderBlocks({ blocks: [...catalog] }, staged)), refused: null };
}
/**
 * The draft with a block's text changed. A block that is only staged keeps its `create`, with the
 * new text. A saved block gets one `update` holding the text, and the block's revision when this
 * agent owns the block (Core checks the revision of the agent's own copy; a shared block has none
 * to check). The saved text typed back removes the update, so the draft is clean again. Returns the
 * same draft when nothing changes, and null when one save cannot carry another staged change.
 */
export function stageBlockText(draft: PromptComposition, blockId: string, text: string, catalog: readonly PromptBlockCatalogItem[]): PromptComposition | null {
  if (blockId === instructionsBlockId) return draft;
  const at = draft.mutations.findIndex(mutation => mutation.block_id === blockId), staged = draft.mutations[at];
  const replace = (mutation: PromptBlockMutation | null) => ({ ...draft, mutations: mutation ? draft.mutations.map((item, index) => index === at ? mutation : item) : draft.mutations.filter((_, index) => index !== at) });
  if (staged?.action === "create") return staged.body === text ? draft : replace({ ...staged, body: text });
  const saved = catalog.find(block => block.id === blockId);
  if (!saved || !saved.capabilities.can_edit) return draft;
  if ((saved.body ?? "") === text) return staged ? replace(null) : draft;
  const update: PromptBlockUpdateMutation = { action: "update", block_id: blockId, ...(saved.ownership === "agent" && typeof saved.revision === "number" ? { expected_revision: saved.revision } : {}), body: text };
  if (staged) return staged.action === "update" && staged.body === text ? draft : replace(update);
  return draft.mutations.length >= maxPromptBlocks ? null : { ...draft, mutations: [...draft.mutations, update] };
}
/**
 * The first staged text Core would refuse, with what to say where: on the page's save alert
 * (`save`), in the Preview view (`preview`), and beside the field (`field`). Only staged text is
 * judged; a saved block's text is Core's own.
 */
export function compositionTextProblem(draft: PromptComposition, blocks: readonly BuilderBlock[], inputs: readonly Pick<PromptTemplateInput, "name">[] = []): { blockId: string; field: string; save: string; preview: string } | null {
  const byId = new Map(blocks.map(block => [block.id, block]));
  for (const mutation of draft.mutations) {
    if (mutation.action === "reset" || typeof mutation.body !== "string") continue;
    const block = byId.get(mutation.block_id), type = mutation.action === "create" ? mutation.block_type : block?.type ?? "static";
    const field = blockTextProblem(mutation.body, type, inputs);
    if (!field) continue;
    const name = block?.label ?? "A block", blank = field === blockMessages.textRequired;
    return {
      blockId: mutation.block_id, field,
      save: blank ? `${name} has no prompt text. Add text in Prompt Builder, or remove the block.` : `${name} can’t be saved: ${field}`,
      preview: blank ? `${name} has no prompt text. Add text in Build to preview.` : `${name} can’t be previewed: ${field}`,
    };
  }
  return null;
}

/**
 * Drop one block that is only staged for creation: its mutation and its place in the selection. A saved block is never dropped here. Returns the same draft when there is nothing to drop.
 */
export function discardStagedBlock(draft: PromptComposition, id: string): PromptComposition {
  if (!draft.mutations.some(mutation => mutation.action === "create" && mutation.block_id === id)) return draft;
  return { blockIds: draft.blockIds.filter(item => item !== id), mutations: draft.mutations.filter(mutation => mutation.block_id !== id) };
}
const listed = (names: readonly string[]) => names.length <= 2 ? names.join(" and ") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
/**
 * Core's refusal of a save, when it is about a dynamic template (the Core checkout answers 400
 * `{ message: "Invalid prompt block mutation", error }` with user_templates.py's reason), in plain
 * words. Null when the refusal is about something else.
 *
 * Core does not say which block (its reason is the template's alone), so the block is worked out
 * from the staged dynamic texts: for an unknown value, the ones that output that value; otherwise
 * the ones the page cannot itself be sure Core parses (`scanTemplate(...).plain` is false, or a value
 * the list does not offer). A text the page can vouch for is never blamed. When that leaves one
 * block, the message names it; when several remain, the message names them all and each gets the
 * reason. If the narrowing leaves none (Core refused what looked plain), every staged dynamic text
 * is a candidate, as before.
 */
export function templateRefusal(error: unknown, draft: PromptComposition, blocks: readonly BuilderBlock[], inputs: readonly Pick<PromptTemplateInput, "name">[] = []): PromptBuilderProblem | null {
  const said = `${(error as { message?: unknown } | null)?.message ?? ""} ${JSON.stringify((error as { body?: unknown } | null)?.body ?? "")}`;
  const unknown = /Unknown prompt template variables: \[\s*\\?['"]?([A-Za-z_][A-Za-z0-9_]*)/.exec(said)?.[1];
  const reason = unknown ? blockMessages.unknownValue(`{{ ${unknown} }}`)
    : /Prompt templates cannot use/.test(said) ? blockMessages.templateSyntax
      : /Invalid prompt template|Prompt template (body|rendered)/.test(said) ? blockMessages.templateUnreadable : null;
  if (!reason) return null;
  const byId = new Map(blocks.map(block => [block.id, block]));
  const staged = draft.mutations.filter((mutation): mutation is (PromptBlockCreateMutation | PromptBlockUpdateMutation) & { body: string } => mutation.action !== "reset" && typeof mutation.body === "string" && (mutation.action === "create" ? mutation.block_type : byId.get(mutation.block_id)?.type) === "dynamic");
  if (!staged.length) return null;
  const known = new Set(inputs.map(input => input.name));
  const suspect = staged.filter(mutation => {
    const scan = scanTemplate(mutation.body);
    if (unknown) return scan.names.includes(unknown);
    return !scan.plain || known.size > 0 && scan.names.some(name => !known.has(name));
  });
  const blamed = suspect.length ? suspect : staged;
  const labels = blamed.map(mutation => byId.get(mutation.block_id)?.label ?? "A dynamic template");
  const subject = labels.length === 1 ? `${labels[0]} can’t be saved` : `One of ${listed(labels)} can’t be saved`;
  return { kind: "refused", reason: `${subject}: ${reason}`, target: { ...promptBuilderTarget }, fields: Object.fromEntries(blamed.map(mutation => [mutation.block_id, { body: mutation.body, reason }])) };
}
/**
 * Why AgentFlow refused the last Save for this block's text, while the block still holds that text;
 * "" otherwise. `error` is the last Save's error. Said beside the block's text: on its field while it
 * is included, in its details while it is left out.
 */
export function refusedTextReason(error: unknown, blockId: string, body: string | null): string {
  const field = error instanceof PromptBuilderSaveError ? error.fields?.[blockId] : undefined;
  return field && field.body === body ? field.reason : "";
}

/**
 * The blocks a save of this draft creates although the prompt does not include them: staged for
 * creation, then left out. Core has no way to delete a block, so they stay in the library.
 */
export function createdNotIncluded(draft: Pick<PromptComposition, "blockIds" | "mutations">): string[] {
  return draft.mutations.filter(mutation => mutation.action === "create" && !draft.blockIds.includes(mutation.block_id)).map(mutation => blockLabel(mutation.block_id));
}
/** What the page's saved confirmation adds when a save created blocks the prompt does not include; "" when it created none. */
export function createdNotIncludedNote(names: readonly string[]): string {
  if (!names.length) return "";
  return names.length === 1 ? `${names[0]} was created and is in the block library, not in the prompt.` : `${listed(names)} were created and are in the block library, not in the prompt.`;
}
/** Said in the builder before Save, while the draft holds new blocks that are left out. */
export function createdNotIncludedWarning(names: readonly string[]): string {
  if (!names.length) return "";
  return names.length === 1 ? `${names[0]} is new and not included. Save changes will still create it, and a saved block can’t be deleted. To drop it, discard it from its details.`
    : `${listed(names)} are new and not included. Save changes will still create them, and a saved block can’t be deleted. To drop one, discard it from its details.`;
}

type Listener = (event: { agentId: string; created: string[] }) => void;
const listeners = new Set<Listener>();
/**
 * Told when a builder save was confirmed. The scene definition cannot reach the workspace (it
 * imports no component code), so P10's component subscribes and refreshes what the page shows.
 */
export function onPromptCompositionSaved(listener: Listener) { listeners.add(listener);return () => { listeners.delete(listener); }; }
/** `created`: the names of the blocks that save created without including them (`createdNotIncluded`). */
export function announcePromptCompositionSaved(agentId: string, created: readonly string[] = []) { for (const listener of [...listeners]) listener({ agentId, created: [...created] }); }

// ---- SDK ---------------------------------------------------------------------------------------

interface PromptRead { config: AgentPromptConfig; blocks: AgentPromptBlocksList }
interface State { base: PromptRead; conflict: boolean }
const conflictProblem: PromptBuilderProblem = { kind: "conflict", reason: promptBuilderMessages.conflict, target: { ...promptBuilderTarget } };
const snapshotOf = (read: PromptRead, conflict: boolean): PromptCompositionSnapshot => ({
  revision: read.config.revision, catalogRevision: read.blocks.catalog_revision || read.config.catalog_revision, blockIds: [...read.config.prompt_block_ids],
  effectiveBlockIds: read.config.effective_prompt_block_ids.length ? [...read.config.effective_prompt_block_ids] : [...read.config.prompt_block_ids], blocks: read.blocks.blocks, conflict,
  availableInputs: [...read.blocks.available_inputs ?? []],
});
/** A staged text Core would refuse, as the reason a save must not go ahead. */
function textProblem(base: PromptRead, draft: PromptComposition): PromptBuilderProblem | null {
  const found = compositionTextProblem(draft, builderBlocks({ blocks: base.blocks.blocks }, draft), base.blocks.available_inputs ?? []);
  return found ? { kind: "refused", reason: found.save, target: { ...promptBuilderTarget } } : null;
}
const moved = (a: PromptRead, b: PromptRead) => { const left = snapshotOf(a, false), right = snapshotOf(b, false);return left.revision !== right.revision || left.catalogRevision !== right.catalogRevision; };

export function sdkPromptBuilder(context: SdkAgentsContext): PromptBuilderRepository {
  /** Per agent: the prompt the builder's draft started from, and whether a save found it changed. */
  const states = new Map<string, State>();
  const fromHandle = (id: string): PromptRead | null => { const prompt = context.handles.get(id)?.prompt;return prompt ? { config: prompt.config, blocks: prompt.blocks } : null; };
  const snapshot = (id: string) => { const state = states.get(id);return state ? snapshotOf(state.base, state.conflict) : null; };
  /** The agent's prompt resource, when the SDK has one with the reads the builder needs. */
  function supported(sdk: DefinitionClient) {
    return typeof sdk.agents?.prompts?.get === "function";
  }
  async function read(sdk: DefinitionClient, id: string): Promise<PromptRead> {
    const value = context.handle(id), api = promptApi(sdk, value);
    const [config, blocks] = await Promise.all([api.config(), api.blocks()]);
    // The agent's cached prompt follows every read, as a detail read leaves it (sdk-context.ts `readDetail`).
    const own = instructionsOf(config, blocks);
    value.prompt = { config, blocks, editable: own.editable ? own.block : null };
    return { config, blocks };
  }
  return {
    promptCompositionSnapshot: snapshot,
    async loadPromptComposition(id, signal) {
      const value = context.handle(id), sdk = context.client(signal);
      if (!supported(sdk)) throw new PromptBuilderLoadError("unavailable", new AgentOperationUnavailableError("loadPromptComposition", "the SDK has no prompt resource."));
      const api = promptApi(sdk, value);
      // Read separately so the message can say which of the two could not be read.
      const [config, blocks] = await Promise.allSettled([api.config(), api.blocks()]);
      signal.throwIfAborted();
      if (config.status === "rejected") throw new PromptBuilderLoadError("settings", config.reason);
      if (blocks.status === "rejected") throw new PromptBuilderLoadError("library", blocks.reason);
      const own = instructionsOf(config.value, blocks.value);
      value.prompt = { config: config.value, blocks: blocks.value, editable: own.editable ? own.block : null };
      states.set(id, { base: { config: config.value, blocks: blocks.value }, conflict: false });
      return snapshot(id)!;
    },
    adoptPromptComposition(id) {
      const state = states.get(id), latest = fromHandle(id);
      if (!state) return null;
      // With no unsaved composition there is nothing a conflict protects: this read is where the next draft starts.
      if (latest) states.set(id, { base: latest, conflict: false });
      return snapshot(id);
    },
    settlePromptComposition(id, sent) {
      const state = states.get(id), latest = fromHandle(id);
      if (!state) return null;
      if (!latest) return { applied: false, snapshot: snapshot(id)! };
      const applied = compositionReflects(sent, snapshotOf(latest, false));
      // Applied: the read is the saved state. Not applied and the prompt moved anyway: someone else saved it.
      if (applied) states.set(id, { base: latest, conflict: false });
      else if (moved(state.base, latest)) state.conflict = true;
      return { applied, snapshot: snapshot(id)! };
    },
    forgetPromptComposition(id) { states.delete(id); },
    async checkPromptComposition(id, draft, signal) {
      context.handle(id, true);
      const state = states.get(id);
      if (!state) return { kind: "unloaded", reason: promptBuilderMessages.unloaded, target: { ...promptBuilderTarget } };
      if (state.conflict) return conflictProblem;
      const limit = compositionLimit(draft);
      if (limit) return limit;
      // A staged text Core would refuse stops the whole Save here, before any domain is written.
      const text = textProblem(state.base, draft);
      if (text) return text;
      // The SDK refuses a save whose expected revision is below 1; say why instead of surfacing its TypeError.
      if (!(state.base.config.revision >= 1)) return { kind: "refused", reason: promptBuilderMessages.unsaved };
      let fresh: PromptRead;
      try { fresh = await read(context.client(signal), id); }
      catch { return { kind: "refresh", reason: promptBuilderMessages.refresh }; }
      if (moved(state.base, fresh)) { state.conflict = true;return conflictProblem; }
      return null;
    },
    async savePromptComposition(id, draft) {
      const value = context.handle(id, true), state = states.get(id);
      if (!state) throw new PromptBuilderSaveError({ kind: "unloaded", reason: promptBuilderMessages.unloaded, target: { ...promptBuilderTarget } });
      if (state.conflict) throw new PromptBuilderSaveError(conflictProblem);
      const limit = compositionLimit(draft) ?? textProblem(state.base, draft);
      if (limit) throw new PromptBuilderSaveError(limit);
      const payload = compositionSavePayload(snapshotOf(state.base, false), draft);
      const writer = context.writer(), sdk = writer.sdk;
      try { await writer.send(() => promptApi(sdk, value).save(payload)); }
      catch (error) {
        const code = (error as { status_code?: unknown } | null)?.status_code;
        // A versioned write refused for its revisions: the saved prompt changed between the check and the write.
        if (code === 409) { state.conflict = true;throw new PromptBuilderSaveError(conflictProblem, { cause: error }); }
        // Core refused a template the page could not judge: its reason goes to the block's text field, in plain words.
        const template = code === 400 ? templateRefusal(error, draft, builderBlocks({ blocks: state.base.blocks.blocks }, draft), state.base.blocks.available_inputs ?? []) : null;
        if (template) throw new PromptBuilderSaveError(template, { cause: error });
        if (typeof code === "number" && code >= 400 && code < 500) throw new PromptBuilderSaveError({ kind: "refused", reason: code === 403 ? promptBuilderMessages.forbidden : promptBuilderMessages.refused, target: { ...promptBuilderTarget } }, { cause: error });
        throw error;
      }
      const fresh = await confirmRead(() => read(sdk, id), "Prompt blocks could not be confirmed. Save again to check what was saved.");
      // The confirming read is the saved state either way: the next draft starts from it.
      state.base = fresh;state.conflict = false;
      const saved = snapshot(id)!;
      if (!compositionReflects(draft, saved)) throw new WriteUnconfirmedError("Prompt blocks could not be confirmed: the saved prompt is different from what was sent.", { observed: { snapshot: saved } });
      return saved;
    },
    async previewPromptDraft(id, draft, signal) {
      const value = context.handle(id), sdk = context.client(signal);
      const preview = await sdk.agents.prompts.preview(value.id, { prompt_config: draft });
      signal.throwIfAborted();
      const rendered = preview.rendered_blocks.map(block => block.body).filter(body => body.trim());
      return rendered.length ? rendered.join("\n\n") : preview.system_prompt;
    },
  };
}
