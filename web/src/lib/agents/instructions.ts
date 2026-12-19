// Agent repository domain: plain-text instructions and the published prompt. Owner: P09, then P06 (see docs/workflows/scenes/README.md).
//
// An agent's plain-text instructions are one dedicated prompt block, `instructions`. Saving the
// text is a versioned `prompts.save`: the block is updated, created, or left out of the prompt when
// the text is cleared, and every other included block ID is sent back unchanged, in order.
//
// Three things keep a save from overwriting text it has not seen:
//   - The baseline. What the user started editing from (the block's text and revision) is kept per
//     agent. A save first reads the prompt again; if the instructions block is not the one the
//     baseline holds (its revision, whether it exists, whether it is included), that is a conflict
//     and nothing is written. If only other things moved (Prompt Builder
//     saved other blocks: a new selection, a new prompt revision), the save is rebased onto them.
//   - The conflict. Once found, by that read or by a 409 answer, it stays until `loadInstructions`
//     succeeds. Until then every save is refused, so a stale write is never retried silently.
//   - The refresh. If that read fails, nothing is written.
// P10's builder save runs before this one in an aggregate Save; the read here is what picks up its
// selection and revision.
import type { AgentPromptFullPreview } from "../responses/prompts.ts";
import type { PromptBlockMutation, PromptConfigurationSaveOptions, AgentPreviewOptions as ProspectivePromptFullPreviewOptions } from "../responses/resources/agents.ts";
import type { PromptBlockCreateMutation, PromptConfigurationDraft } from "@es-agentflow/sdk";
import type { PromptBlockCatalog as AgentPromptBlocksList, AgentPromptBlocks as AgentPromptConfig, PromptBlockCatalogItem } from "../responses/prompts.ts";
import type { AgentDetail } from "../agents.ts";
import { operations } from "./errors.ts";
import { blockLabel, laneFor, promptLanes } from "./prompt-builder.ts";
import { insertBySlot, moveAllowed } from "./prompt-slots.ts";
import type { SlottedBlock } from "./prompt-slots.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";
import { instructionsBlockId, instructionsOf, promptApi } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmRead } from "./write-outcome.ts";

export { instructionsBlockId };
/** The description a newly created instructions block is given. */
export const instructionsBlockDescription = "User-authored guidance for this agent";
/** The control the save alert offers to go to when instructions are in conflict. */
export const reloadInstructionsTarget = { label: "Instructions", section: "instructions", selector: "#p09-reload-instructions" } as const;
/** The field the save alert offers to go to when the server refused the text. */
export const instructionsFieldTarget = { label: "Instructions", section: "instructions", selector: "#agent-instructions" } as const;
export const instructionsMessages = {
  /** Shown where Save was pressed. Block Preview states the conflict itself, beside Reload instructions. */
  conflict: "The saved instructions changed after you started editing. Reload instructions before saving.",
  /** Save is the retry: it reads the prompt again first. */
  refresh: "Couldn’t check the saved instructions, so nothing was written over them. Save again to retry.",
  managed: "These instructions are managed and can’t be edited here.",
  /** The server answered the instruction write with a refusal (4xx). Nothing was saved, in any section. */
  refused: "AgentFlow didn’t accept the instructions, so nothing was saved.",
  forbidden: "You don’t have permission to change these instructions, so nothing was saved.",
} as const;

export type InvocationMode = "direct" | "delegated";
/** One included prompt block other than the instructions, as Block Preview shows it. */
export interface PromptBlockSummary {
  id: string;
  label: string;
  description: string;
  /** The block's stored source text, or null when it has none (the runtime fills it in). */
  source: string | null;
  /** "runtime": filled in when the agent runs. "managed": its source cannot be edited. "editable": Prompt Builder can edit it. */
  kind: "editable" | "managed" | "runtime";
}
/** The saved instructions and the prompt they belong to. */
export interface InstructionsSnapshot {
  /** The instruction text in the prompt: the block's body while it is included, otherwise empty. */
  text: string;
  /** The instructions block exists in the block catalog. */
  exists: boolean;
  /** It is one of the prompt's selected blocks. */
  included: boolean;
  /** The text can be edited here: there is no block yet, or it is a literal block that allows editing. */
  editable: boolean;
  blockRevision: number | null;
  revision: number;
  catalogRevision: string;
  /** The saved selection, in order, including the instructions block when it is included. */
  blockIds: string[];
  /** The other included blocks, in saved order. */
  blocks: PromptBlockSummary[];
  /** True from the moment a save finds the saved instructions changed until `loadInstructions` succeeds. */
  conflict: boolean;
  /** While in conflict: the instruction text that is saved now, when a read has shown it. Null otherwise. */
  conflictText: string | null;
}
/** Why a save of the instructions cannot go ahead, for the pre-save check. */
export interface InstructionsProblem { kind: "conflict" | "refresh" | "managed" | "refused" | "tooLong"; reason: string; target?: { label: string; section: string; selector: string } }
/** A save of the instructions that was stopped before anything was written. `guidance` is shown on the page's save alert. */
export class InstructionsSaveError extends WriteRejectedError {
  readonly kind: InstructionsProblem["kind"];
  readonly guidance: string;
  readonly target?: InstructionsProblem["target"];
  constructor(problem: InstructionsProblem, options?: ErrorOptions) {
    super(problem.reason, options);
    this.name = "InstructionsSaveError";
    this.kind = problem.kind;this.guidance = problem.reason;
    if (problem.target) this.target = problem.target;
  }
}

export interface InstructionsRepository {
  /**
   * SDK: `prompts.save` (root or specialist) with the ordered block IDs, one block mutation and
   * both expected revisions, after a read that checks the baseline, then a read that confirms.
   * Rejects with InstructionsSaveError when the saved instructions changed (a conflict), could not
   * be read again, or are managed; nothing was written.
   */
  saveInstructions(id: string, instructions: string): Promise<AgentDetail>;
  /** The saved instructions as last read for this agent, without a request. Null before any read. */
  instructionsSnapshot(id: string): InstructionsSnapshot | null;
  /** Take the agent's most recent read as the baseline a draft starts from, which also ends a conflict. Call only while the draft has no unsaved text. */
  adoptInstructions(id: string): InstructionsSnapshot | null;
  /** SDK: `prompts.get_config` and `prompts.list_blocks`. The result becomes the baseline and ends a conflict. */
  loadInstructions(id: string, signal: AbortSignal): Promise<InstructionsSnapshot>;
  /** The pre-save check: reads the prompt again and resolves the reason a save must not go ahead, or null. Writes nothing. */
  checkInstructions(id: string, signal: AbortSignal): Promise<InstructionsProblem | null>;
  /** SDK: `agents.prompts.full_preview` / `agents.subagents.prompts.full_preview` of the saved prompt. */
  publishedPrompt(id: string, mode: InvocationMode, signal: AbortSignal): Promise<AgentPromptFullPreview>;
  /** SDK: `agents.prompts.defaults` — default blocks offered before an agent exists. */
  defaultPromptBlocks(signal: AbortSignal): Promise<import("../responses/prompts.ts").PromptBlockCatalog & {prompt_block_ids:string[]}>;
  /** SDK: `agents.prompts.prospective_full_preview` — preview for an agent that is not created yet. */
  prospectivePrompt(input: ProspectivePromptFullPreviewOptions, signal: AbortSignal): Promise<AgentPromptFullPreview>;
}
/** Every operation of InstructionsRepository. Keep it complete: the compiler rejects a missing name. */
export const instructionsOperations = operations<InstructionsRepository>()(["saveInstructions", "instructionsSnapshot", "adoptInstructions", "loadInstructions", "checkInstructions", "publishedPrompt", "defaultPromptBlocks", "prospectivePrompt"]);

/** A prompt read: the saved configuration and its block catalog. */
export interface PromptRead { config: AgentPromptConfig; blocks: AgentPromptBlocksList }
/** A block the catalog gives no name: named as Core names every block, from its ID (prompt-builder.ts `blockLabel`). */
const titled = blockLabel;
function summary(id: string, block: PromptBlockCatalogItem | undefined): PromptBlockSummary {
  // A selected ID the catalog does not list is still shown, by a readable form of its ID.
  if (!block) return { id, label: titled(id), description: "", source: null, kind: "managed" };
  const source = block.body && block.body.trim() ? block.body : null;
  const kind = block.source_kind === "managed_runtime" ? "runtime" : !block.capabilities.can_edit || block.ownership === "framework" ? "managed" : "editable";
  return { id, label: block.label?.trim() || titled(id), description: block.description ?? "", source, kind };
}
/** The instructions and the other included blocks of a prompt read (Xplor `promptInstructionsFromCatalog`). */
export function instructionsFromPrompt(read: { config: Pick<AgentPromptConfig, "prompt_block_ids" | "effective_prompt_block_ids" | "revision" | "catalog_revision">; blocks: Pick<AgentPromptBlocksList, "blocks"> }): Omit<InstructionsSnapshot, "conflict" | "conflictText"> {
  const { config, blocks } = read, byId = new Map(blocks.blocks.map(block => [block.id, block]));
  // The same reading the agent's detail uses (sdk-context.ts).
  const { block, included, text, editable } = instructionsOf(config, blocks);
  // What is shown is what the prompt actually includes; what is saved back is the saved selection.
  const shown = config.effective_prompt_block_ids.length ? config.effective_prompt_block_ids : config.prompt_block_ids;
  return {
    text, exists: block !== null, included, editable,
    blockRevision: block?.revision ?? null, revision: config.revision, catalogRevision: config.catalog_revision,
    blockIds: [...config.prompt_block_ids],
    blocks: shown.filter(id => id !== instructionsBlockId).map(id => summary(id, byId.get(id))),
  };
}
/** The mutation that creates the dedicated instructions block with this text: the same one for a saved agent's first instructions, a create request and a prospective preview. */
export function instructionsCreateMutation(text: string): PromptBlockCreateMutation {
  return { action: "create", block_id: instructionsBlockId, block_type: "static", body: text, description: instructionsBlockDescription, message: "system", mode: "cached", scope: "conversation", tags: [] };
}
/** True when the text in the prompt is what `sent` asked for: the text itself (or trimmed), or no instructions for blank text. */
export function instructionsReflect(sent: string, saved: Pick<InstructionsSnapshot, "text" | "included">): boolean {
  if (!sent.trim()) return !saved.included || !saved.text.trim();
  return saved.included && (saved.text === sent || saved.text === sent.trim());
}

export function instructionsSavePayload(saved: Omit<InstructionsSnapshot, "conflict" | "conflictText">, text: string, slots?: readonly SlottedBlock[]): PromptConfigurationSaveOptions | null {
  const keep = text.trim().length > 0, others = saved.blockIds.filter(id => id !== instructionsBlockId);
  if (!keep && !saved.included) return null;
  const revisions = { expected_revision: saved.revision, expected_catalog_revision: saved.catalogRevision };
  if (!keep) return { prompt_block_ids: others, ...revisions };
  const mutation: PromptBlockMutation = saved.exists
    ? { action: "update", block_id: instructionsBlockId, ...(saved.blockRevision !== null ? { expected_revision: saved.blockRevision } : {}), body: text }
    : instructionsCreateMutation(text);
  return { prompt_block_ids: saved.included ? [...saved.blockIds] : slots ? withInstructionsPlaced(others, { slots: [...slots] }) : [instructionsBlockId, ...others], ...revisions, block_mutations: [mutation] };
}

type Listener = (event: { kind: "saved" | "baseline"; detail: AgentDetail }) => void;
const listeners = new Set<Listener>();
/**
 * Told when an instruction save produced a newer saved detail: "saved" for a confirmed save,
 * "baseline" for a read that shows other text than was sent. The scene definition cannot reach the
 * workspace (it imports no component code), so P09's component subscribes and hands the detail to it.
 */
export function onInstructionsDetail(listener: Listener) { listeners.add(listener);return () => { listeners.delete(listener); }; }
export function announceInstructionsDetail(kind: "saved" | "baseline", detail: AgentDetail) { for (const listener of [...listeners]) listener({ kind, detail }); }

const conflictProblem: InstructionsProblem = { kind: "conflict", reason: instructionsMessages.conflict, target: { ...reloadInstructionsTarget } };
const refreshProblem: InstructionsProblem = { kind: "refresh", reason: instructionsMessages.refresh };
const movedProblem: InstructionsProblem = { kind: "refused", reason: "The prompt’s other blocks were saved at the same moment, so nothing was saved. Save again." };
const unsavedPromptProblem: InstructionsProblem = { kind: "managed", reason: "This agent’s prompt has no saved revision yet, so its instructions can’t be saved here." };
const managedProblem: InstructionsProblem = { kind: "managed", reason: instructionsMessages.managed };

/** `latest` is the read that showed the conflict, so the user can see what is saved before reloading. */
interface State { base: PromptRead; conflict: boolean; pending: string | null; latest?: PromptRead | null }
export function sdkInstructions(context: SdkAgentsContext): InstructionsRepository {
  /** Per agent: the prompt the current draft started from, whether it is in conflict, and text a save sent without learning the outcome. */
  const states = new Map<string, State>();
  const fromHandle = (id: string): PromptRead | null => { const prompt = context.handles.get(id)?.prompt;return prompt ? { config: prompt.config, blocks: prompt.blocks } : null; };
  function stateFor(id: string) {
    const known = states.get(id);
    if (known) return known;
    const base = fromHandle(id);
    if (!base) return null;
    const state: State = { base, conflict: false, pending: null };
    states.set(id, state);
    return state;
  }
  const snapshot = (id: string): InstructionsSnapshot | null => { const state = stateFor(id);return state ? { ...instructionsFromPrompt(state.base), conflict: state.conflict, conflictText: state.conflict && state.latest ? instructionsFromPrompt(state.latest).text : null } : null; };
  async function read(sdk: ReturnType<SdkAgentsContext["client"]>, id: string): Promise<PromptRead> {
    const value = context.handle(id), api = promptApi(sdk, value);
    const [config, blocks] = await Promise.all([api.config(), api.blocks()]);
    // The agent's cached prompt follows every read, as a detail read leaves it (sdk-context.ts `readDetail`).
    const own = instructionsOf(config, blocks);
    value.prompt = { config, blocks, editable: own.editable ? own.block : null };
    return { config, blocks };
  }
  /**
   * Judge a fresh read against the baseline. True: the instructions block is as the draft found it
   * (or holds what this session's own unconfirmed save sent), and the baseline moves to the fresh
   * read, which rebases the draft onto any other change. False: a conflict; the baseline is kept.
   */
  function rebase(state: State, fresh: PromptRead): boolean {
    const was = instructionsFromPrompt(state.base), now = instructionsFromPrompt(fresh);
    // The block's revision says whether its text was saved again; a block without one is judged by its text.
    const same = was.exists === now.exists && was.included === now.included && was.blockRevision === now.blockRevision && (now.blockRevision !== null || was.text === now.text);
    const own = state.pending !== null && instructionsReflect(state.pending, now);
    if (!same && !own) { state.conflict = true;state.latest = fresh;return false; }
    state.base = fresh;state.pending = null;
    return true;
  }
  /** The detail the workspace shows, with the instruction text and editability as this module reads them. */
  const withInstructions = (detail: AgentDetail, saved: Omit<InstructionsSnapshot, "conflict" | "conflictText">): AgentDetail => ({ ...detail, instructions: saved.text, instructionsEditable: saved.editable });
  return {
    instructionsSnapshot: snapshot,
    adoptInstructions(id) {
      const base = fromHandle(id);
      if (!base) return snapshot(id);
      // With no unsaved text there is nothing a conflict protects: this read is where the next draft starts.
      states.set(id, { base, conflict: false, pending: null });
      return snapshot(id);
    },
    async loadInstructions(id, signal) {
      const base = await read(context.client(signal), id);
      signal.throwIfAborted();
      states.set(id, { base, conflict: false, pending: null });
      return snapshot(id)!;
    },
    async checkInstructions(id, signal) {
      context.handle(id, true);
      const state = stateFor(id);
      // Nothing has been read for this agent yet: the save itself reads first.
      if (!state) return null;
      if (state.conflict) return conflictProblem;
      let fresh: PromptRead;
      try { fresh = await read(context.client(signal), id); }
      catch { return refreshProblem; }
      if (!rebase(state, fresh)) return conflictProblem;
      const now = instructionsFromPrompt(fresh);
      return now.exists && !now.editable ? managedProblem : null;
    },
    async saveInstructions(id, instructions) {
      const value = context.handle(id, true);
      let state: State | null = stateFor(id);
      if (state?.conflict) throw new InstructionsSaveError(conflictProblem);
      // Read the prompt at the moment of writing: an earlier step of the same Save (Prompt Builder) may have just changed it.
      let fresh: PromptRead;
      try { fresh = await read(context.client(), id); }
      catch (error) { throw new InstructionsSaveError(refreshProblem, { cause: error }); }
      if (!state) { state = { base: fresh, conflict: false, pending: null };states.set(id, state); }
      else if (!rebase(state, fresh)) throw new InstructionsSaveError(conflictProblem);
      const current = state, saved = instructionsFromPrompt(fresh);
      if (saved.exists && !saved.editable) throw new InstructionsSaveError(managedProblem);
      const payload = instructionsSavePayload(saved, instructions, instructionsSlots(fresh.blocks));
      // The SDK refuses a save whose expected revision is below 1; say why instead of surfacing its TypeError.
      if (payload && !(saved.revision >= 1)) throw new InstructionsSaveError(unsavedPromptProblem);
      const writer = context.writer(), sdk = writer.sdk;
      if (payload) {
        try { await writer.send(() => promptApi(sdk, value).save(payload)); }
        catch (error) {
          // A versioned write that was refused for its revisions: someone else saved in between.
          const code = (error as { status_code?: unknown } | null)?.status_code;
          if (code === 409) {
            // A revision moved between this save's read and its write. Read again to see which: only a
            // change to the instructions block is a conflict. Anything else (other blocks, the prompt
            // revision) is rebased onto, and the same Save can simply be pressed again.
            let latest: PromptRead;
            try { latest = await read(context.client(), id); }
            catch (readError) { throw new InstructionsSaveError(refreshProblem, { cause: readError }); }
            if (!rebase(current, latest)) throw new InstructionsSaveError(conflictProblem, { cause: error });
            // Nothing this save sent a revision for has moved: the server refused it for a reason of its own.
            const moved = latest.config.revision !== payload.expected_revision || latest.config.catalog_revision !== payload.expected_catalog_revision;
            throw new InstructionsSaveError(moved ? movedProblem : { kind: "refused", reason: instructionsMessages.refused, target: { ...instructionsFieldTarget } }, { cause: error });
          }
          if (error instanceof WriteUnconfirmedError) current.pending = instructions;
          // Any other definite refusal: say which part was refused, wherever Save was pressed.
          if (typeof code === "number" && code >= 400 && code < 500) throw new InstructionsSaveError({ kind: "refused", reason: code === 403 ? instructionsMessages.forbidden : instructionsMessages.refused, target: { ...instructionsFieldTarget } }, { cause: error });
          throw error;
        }
      }
      let detail: AgentDetail;
      try { detail = await confirmRead(() => context.readDetail(sdk, value), "Instructions could not be confirmed. Save again to check what was saved."); }
      catch (error) { if (payload) current.pending = instructions;throw error; }
      const after = fromHandle(id)!, seen = instructionsFromPrompt(after);
      // The confirming read is the saved state either way: the next draft starts from it.
      current.base = after;current.pending = null;
      const confirmed = withInstructions(detail, seen);
      if (!instructionsReflect(instructions, seen)) throw new WriteUnconfirmedError("Instructions could not be confirmed: the saved text is different from what was sent.", { observed: { detail: confirmed } });
      return confirmed;
    },
    async publishedPrompt(id, mode, signal) {
      const value = context.handle(id), sdk = context.client(signal);
      // The published prompt is the saved one: `prompt_config: null` never carries a draft.
      const options = { prompt_config: null, invocation_mode: mode };
      const preview = await sdk.agents.prompts.preview(value.id, options);
      signal.throwIfAborted();
      return preview;
    },
    async defaultPromptBlocks(signal) { const sdk=context.client(signal);const [blocks,template]=await Promise.all([sdk.agents.prompts.new_agent_catalog(),sdk.agents.new_agent_template()]);signal.throwIfAborted();return {...blocks,prompt_block_ids:template.prompt_block_ids}; },
    // A read: Core renders the draft it is sent and saves nothing.
    async prospectivePrompt(input, signal) { const preview = await context.client(signal).agents.preview(input);signal.throwIfAborted();return preview; },
  };
}

// ---- The longest instruction text (P06 and P09) --------------------------------------------------
/** Core refuses a prompt block body longer than this (app/endpoints/shared.py PROMPT_BLOCK_BODY_MAX_CHARS, checkout of 2026-09-02). */
export const instructionsMaxLength = 64_000;
/** Characters as Core counts them: code points, so an emoji is one. */
const lengthOf = (text: string) => text.length <= instructionsMaxLength ? text.length : Array.from(text).length;
const counted = (value: number) => value.toLocaleString("en-US");
/** Why this instruction text cannot be sent, as the field states it, or "" when it can. `text` is the text as it would be sent. */
export function instructionsLengthError(text: string): string {
  const length = lengthOf(text);
  return length > instructionsMaxLength ? `Agent instructions can have up to ${counted(instructionsMaxLength)} characters. This text has ${counted(length)}.` : "";
}

// ---- Before the agent exists (P06) --------------------------------------------------------------
// A creation draft holds the instruction text and, once the user has changed the selection or typed
// instructions, the ordered IDs of the included blocks. Nothing is written before Create.
//   "instructions.text"    absent while there is no text.
//   "instructions.blocks"  absent while the selection is untouched: the create request then names no
//                          blocks and Core applies its defaults. In the draft it never contains the
//                          instructions block; `resolveCreationBlocks` adds it, at its place, for Create.
// Core's rules for a selection (checkout of 2026-09-02; it may not match deployed Core) are followed
// here: only configurable blocks are named (a block that cannot be removed is always in the prompt
// and Core refuses its ID), and blocks keep to their slot (./prompt-slots.ts, shared with Prompt Builder).
declare module "./drafts.ts" {
  interface CreationDrafts {
    "instructions.text": string;
    "instructions.blocks": string[];
  }
}
export const creationTextSlice = "instructions.text", creationBlocksSlice = "instructions.blocks";
/** The SDK and Core accept at most this many block IDs in one composition. */
export const promptBlockLimit = 25;
export const creationInstructionsMessages = {
  /** Create while the default blocks cannot be read: shown as "The agent wasn’t created. … Your entries are still available." */
  defaultsUnavailable: "The default prompt blocks couldn’t be loaded, so this agent’s prompt can’t be checked yet. Try again.",
  tooMany: (count: number) => `A prompt can include up to ${promptBlockLimit} blocks, counting the agent instructions. This draft has ${count}.`,
  /** Blocks the draft includes that the catalog no longer offers. */
  gone: (labels: readonly string[]) => labels.length === 1 ? `The prompt block ${labels[0]} is no longer available. Check the blocks to include, then create the agent again.` : `These prompt blocks are no longer available: ${labels.join(", ")}. Check the blocks to include, then create the agent again.`,
} as const;
/** Create was refused for this scene's part of the draft, before the create request. `field` is the control to go to. */
export class CreationPromptError extends WriteRejectedError {
  readonly field: "text" | "blocks" | null;
  /** The block IDs that are no longer available, when that is the reason. */
  readonly gone: readonly string[];
  constructor(message: string, field: "text" | "blocks" | null, options?: ErrorOptions & { gone?: readonly string[] }) {
    super(message, options);
    this.name = "CreationPromptError";
    this.field = field;this.gone = options?.gone ?? [];
  }
}
/** The parts of the prompt a block can belong to, in prompt order, as the page names them. */
export const promptLaneLabels: Readonly<Record<string, string>> = Object.fromEntries(promptLanes.map(lane => [lane.value, lane.label]));
/** A default block as creation offers it. */
export interface CreationPromptBlock {
  id: string; label: string; description: string;
  /** The part of the prompt it belongs to. */
  lane: string;
  /** Its slot: a block changes places only with blocks of the same slot (a part of the prompt is cut at each block that is fixed in place). */
  slot_id: string;
  /** False: always in the prompt, and never named in a selection. */
  removable: boolean;
  /** False: fixed in place; it cuts its part of the prompt into two slots. */
  movable: boolean;
}
export interface CreationPromptDefaults {
  /** The catalog in prompt order, without the instructions block (it is the text field) and without disabled blocks. */
  blocks: CreationPromptBlock[];
  /** The default selection, in order: configurable blocks only. */
  ids: string[];
  /** The catalog with the instructions block at its place, for the slot rules. */
  slots: SlottedBlock[];
}
/**
 * Where Core will list the instructions block once the agent is created (framework/prompts/catalog.py
 * `build_prompt_block_catalog`): the catalog is sorted by part of the prompt, then `order` (none counts
 * as 10000), then ID. The block's part follows from its create mutation (`laneFor`), and it has no
 * `order`, so it comes after the ordered blocks of its part and by ID among the order-less ones, which
 * can put it before a block that is fixed in place. Its slot is counted from the fixed blocks before it.
 */
function instructionsPlace(list: Pick<AgentPromptBlocksList, "blocks">): { slot_id: string; at: number } {
  const own = list.blocks.findIndex(block => block.id === instructionsBlockId);
  if (own >= 0) return { slot_id: list.blocks[own].slot_id, at: own };
  const created = instructionsCreateMutation(""), lane = laneFor({ type: created.block_type, message: created.message, tags: created.tags });
  const rank = (value: string) => promptLanes.findIndex(item => item.value === value), unordered = 10_000;
  const later = (block: PromptBlockCatalogItem) => {
    if (rank(block.lane) !== rank(lane)) return rank(block.lane) > rank(lane);
    const order = block.order ?? unordered;
    return order !== unordered ? order > unordered : block.id > instructionsBlockId;
  };
  const found = list.blocks.findIndex(later), at = found < 0 ? list.blocks.length : found;
  return { slot_id: `${lane}:${list.blocks.slice(0, at).filter(block => block.lane === lane && !block.capabilities.can_reorder).length}`, at };
}
/**
 * A catalog as the slot rules read it, with the instructions block at the place Core lists it: where
 * it already is, or where a new one will go (`instructionsPlace`). For creation, and for a saved
 * agent whose instructions are created or included again by a save.
 */
export function instructionsSlots(list: Pick<AgentPromptBlocksList, "blocks">): SlottedBlock[] {
  const place = instructionsPlace(list);
  const slots: SlottedBlock[] = list.blocks.filter(block => block.id !== instructionsBlockId).map(block => ({ id: block.id, slot_id: block.slot_id }));
  slots.splice(list.blocks.slice(0, place.at).filter(block => block.id !== instructionsBlockId).length, 0, { id: instructionsBlockId, slot_id: place.slot_id });
  return slots;
}
/** The default catalog as creation uses it. The instructions block is never a choice: it is the text field. */
export function creationPromptDefaults(list: AgentPromptBlocksList & {prompt_block_ids:string[]}): CreationPromptDefaults {
  const slots = instructionsSlots(list);
  const blocks = list.blocks.filter(block => block.id !== instructionsBlockId && block.enabled !== false).map(block => ({ id: block.id, label: block.label?.trim() || titled(block.id), description: block.description ?? "", lane: block.lane, slot_id: block.slot_id, removable: block.capabilities.can_remove, movable: block.capabilities.can_reorder }));
  const configurable = new Set(blocks.filter(block => block.removable).map(block => block.id));
  // Core's default selection names configurable blocks only; a block that cannot be removed is in every prompt without being named.
  return { blocks, ids: list.prompt_block_ids.filter((id, index, all) => configurable.has(id) && all.indexOf(id) === index), slots };
}
/** Include a block at its slot's place (`insertBySlot`). A block that is always included, or unknown, changes nothing. */
export function includePromptBlock(ids: readonly string[], id: string, defaults: Pick<CreationPromptDefaults, "blocks" | "slots">): string[] {
  return defaults.blocks.find(block => block.id === id)?.removable ? insertBySlot(defaults.slots, ids, id) : [...ids];
}
export function removePromptBlock(ids: readonly string[], id: string): string[] { return ids.filter(item => item !== id); }
/**
 * Whether `proposed` is `ids` with one block moved among the blocks of its own slot
 * (`moveAllowed`). The same order is allowed; anything else is not.
 */
export function promptOrderAllowed(ids: readonly string[], proposed: readonly string[], defaults: Pick<CreationPromptDefaults, "slots">): boolean {
  if (proposed.length !== ids.length) return false;
  const first = ids.findIndex((id, index) => proposed[index] !== id);
  if (first < 0) return true;
  // One block moved: either the block that was here went later, or the block that is here now came from later.
  for (const moved of [ids[first], proposed[first]]) {
    const from = ids.indexOf(moved), to = proposed.indexOf(moved);
    if (from < 0 || to < 0) continue;
    const rest = ids.filter(id => id !== moved);
    rest.splice(to, 0, moved);
    if (rest.every((id, index) => id === proposed[index])) return moveAllowed(defaults.slots, ids, from, to);
  }
  return false;
}
const slotRanks = (slots: readonly SlottedBlock[]) => { const ranks = new Map<string, number>(), byId = new Map<string, number>();slots.forEach((block, index) => { if (!ranks.has(block.slot_id)) ranks.set(block.slot_id, index);byId.set(block.id, ranks.get(block.slot_id)!); });return byId; };
/**
 * The selection with the instructions block at its place: Core puts a new block in the last slot of
 * the "Agent instructions" part, and within that slot it goes first (Xplor put it first of all,
 * which Core accepts only when no selected block belongs to an earlier slot).
 */
export function withInstructionsPlaced(ids: readonly string[], defaults: Pick<CreationPromptDefaults, "slots">): string[] {
  const rank = slotRanks(defaults.slots), own = rank.get(instructionsBlockId) ?? -1, next = ids.filter(id => id !== instructionsBlockId);
  const before = next.findIndex(id => (rank.get(id) ?? Infinity) >= own);
  next.splice(before < 0 ? next.length : before, 0, instructionsBlockId);
  return next;
}
/**
 * The prompt composition of a creation draft (Xplor `buildSubAgentCreatePayload`): the block IDs in
 * order and, only when the trimmed text is not blank, the instructions block created and included.
 * It stays where `blockIds` already places it (`withInstructionsPlaced`); otherwise it goes first.
 * The create request and the prospective preview both send exactly this.
 */
export function creationPromptDraft(text: string | undefined, blockIds: readonly string[]): Pick<import("../responses/resources/agents.ts").AgentPreviewOptions,"prompt_config">["prompt_config"] {
  const body = (text ?? "").trim(), others = blockIds.filter(id => id !== instructionsBlockId);
  if (!body) return { prompt_block_ids: others };
  return { prompt_block_ids: blockIds.includes(instructionsBlockId) ? [...new Set(blockIds)] : [instructionsBlockId, ...others], block_mutations: [instructionsCreateMutation(body)] };
}
type CreationPromptValues = { [creationTextSlice]?: string; [creationBlocksSlice]?: string[] };
/**
 * What a creation draft needs settled before Create, whenever it will name blocks (there is
 * instruction text, or the selection was changed). The default blocks are read again, so a selection
 * made earlier is checked against what is offered now: a block that is gone, or can no longer be
 * chosen, refuses Create and names it. The selection is put in slot order and, with text, the
 * instructions block is placed. Text over the limit refuses before any read.
 */
export async function resolveCreationBlocks(values: CreationPromptValues, source: object, signal: AbortSignal): Promise<CreationPromptValues> {
  const text = (values[creationTextSlice] ?? "").trim(), selected = values[creationBlocksSlice];
  if (!selected && !text) return {};
  const tooLong = instructionsLengthError(text);
  if (tooLong) throw new CreationPromptError(tooLong, "text");
  const read = (source as Partial<Pick<InstructionsRepository, "defaultPromptBlocks">>).defaultPromptBlocks;
  let list: Awaited<ReturnType<InstructionsRepository["defaultPromptBlocks"]>>;
  try { if (!read) throw new Error("No default prompt blocks read.");list = await read.call(source, signal);signal.throwIfAborted(); }
  catch (error) { throw new CreationPromptError(creationInstructionsMessages.defaultsUnavailable, null, { cause: error }); }
  const fresh = creationPromptDefaults(list), choices = new Map(fresh.blocks.filter(block => block.removable).map(block => [block.id, block]));
  const ids = (selected ?? fresh.ids).filter(id => id !== instructionsBlockId);
  const gone = ids.filter(id => !choices.has(id));
  if (gone.length) throw new CreationPromptError(creationInstructionsMessages.gone(gone.map(id => fresh.blocks.find(block => block.id === id)?.label ?? titled(id))), "blocks", { gone });
  // The catalog's slots may have moved since the selection was made: slot by slot, each slot's own order kept.
  const rank = slotRanks(fresh.slots), ordered = ids.map((id, index) => ({ id, index })).sort((left, right) => rank.get(left.id)! - rank.get(right.id)! || left.index - right.index).map(item => item.id);
  const placed = text ? withInstructionsPlaced(ordered, fresh) : ordered;
  if (placed.length > promptBlockLimit) throw new CreationPromptError(creationInstructionsMessages.tooMany(placed.length), "blocks");
  return { [creationBlocksSlice]: placed };
}
/** The prompt fields of the create request. Untouched and without text, none: Core applies its default blocks. */
export function creationPromptFields(values: CreationPromptValues): { prompt_block_ids?: string[]; block_mutations?: PromptBlockCreateMutation[] } {
  const ids = values[creationBlocksSlice], text = values[creationTextSlice];
  if (!ids) {
    // With text, `resolveCreationBlocks` must have supplied the blocks; refuse rather than create an agent whose prompt is the instructions alone.
    if ((text ?? "").trim()) throw new CreationPromptError(creationInstructionsMessages.defaultsUnavailable, null);
    return {};
  }
  const tooLong = instructionsLengthError((text ?? "").trim());
  if (tooLong) throw new CreationPromptError(tooLong, "text");
  const draft = creationPromptDraft(text, ids);
  if (draft.prompt_block_ids.length > promptBlockLimit) throw new CreationPromptError(creationInstructionsMessages.tooMany(draft.prompt_block_ids.length), "blocks");
  return { prompt_block_ids: draft.prompt_block_ids, ...(draft.block_mutations ? { block_mutations: draft.block_mutations as PromptBlockCreateMutation[] } : {}) };
}
