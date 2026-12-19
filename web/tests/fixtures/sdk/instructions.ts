// Synthetic Core wire handlers: saved prompt configuration and block catalog. Owner: P09, then P06 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//

// optional `block_mutations` (create / update / reset), and both expected revisions. A stale
// `expected_revision`, `expected_catalog_revision` or block `expected_revision` answers 409 and
// changes nothing, in Core's order (see the handler). A save that creates or edits a block gives the
// catalog a new revision, so a stale `expected_catalog_revision` is caught on the next save. An edit
// of a block this agent does not own leaves the shared block alone and gives the agent its own copy
// at revision 1, as Core does. Every prompt is held as Core holds one (`holdAsCore`,
// ./prompt-builder.ts): lanes, slots and the effective prompt are derived, and a save Core would
// refuse for its block mutations or its selection is refused. `POST …/prompts/full-preview` answers an AgentPromptFullPreview for the saved
// prompt (`prompt_config: null`) in the requested invocation mode.
//
// P06: `GET /api/v1/agent/prompts/block-defaults` answers the seeded default blocks, and
// `POST /api/v1/agent/prompts/prospective-full-preview` answers an AgentPromptFullPreview built from
// the request alone (`composeProspectivePreview`, the endpoint's one owner). Neither changes state.
// Both follow Core's selection rules (`promptSelectionError`, ./prompt-rules.ts; Core checkout of 2026-09-02, which may not
// match deployed Core): slots are assigned as Core assigns them, the default selection names
// configurable blocks only, and a selection Core would refuse is refused. A block body over
// 64,000 characters is refused wherever one is accepted.
import { STYLES, VERBOSITIES, VOICES } from "../../../src/lib/responses/agents.ts";
import type { WireDomain } from "./types.ts";
import { catalogRevision, promptBlock } from "./state.ts";
import type { WirePromptBlock, WirePromptState, WireState } from "./state.ts";
// The two modules import each other; each uses the other's exports only inside functions.
import { holdAsCore, laneOf } from "./prompt-builder.ts";
import { promptSelectionError } from "./prompt-rules.ts";

/** The dedicated block that holds an agent's plain-text instructions. */
export const instructionsBlockId = "instructions";
type Mode = "direct" | "delegated";
/** Published prompt text a test pinned for an agent and mode. Without one, the selected blocks' bodies are joined. */
const published = new WeakMap<WireState, Map<string, Partial<Record<Mode, string>>>>();

/** A block seeded without an `order` of its own gets one from its place in the seed; `order: null` is kept, as Core's registered blocks have none. */
export const unsetOrder = -1;
/**
 * A block's display name as Core derives it from the block's ID (framework/prompts/catalog.py
 * `prompt_block_catalog_item`: `name.replace("_", " ").replace("-", " ").title()`). Python's
 * `title()` starts a word at every letter that does not follow a letter, so `tone2b` is "Tone2B".
 */
export const coreLabel = (id: string) => id.replace(/[_-]/g, " ").toLowerCase().replace(/(^|[^a-z])([a-z])/g, (_, before: string, letter: string) => before + letter.toUpperCase());
/** A prompt block as `GET …/prompts/blocks` lists it, from the seeded shape with overrides. */
export function wireBlock(id: string, overrides: Partial<Omit<WirePromptBlock, "body">> & { body?: string | null } = {}): WirePromptBlock {
  const label = overrides.label ?? coreLabel(id);
  return { ...promptBlock(), id, name: id, label, description: `${label} description`, body: `${label} body.`, lane: "conversation_context", slot_id: id, revision: 1, owner_agent_id: null, order: unsetOrder, ...overrides } as WirePromptBlock;
}
/** The dedicated instructions block with this text. */
export const instructionsBlock = (body: string, overrides: Partial<WirePromptBlock> = {}) => wireBlock(instructionsBlockId, { label: "Instructions", description: "User-authored guidance for this agent", body, lane: "agent_instructions", ownership: "agent", revision: 4, order: 0, ...overrides });
/** A framework-owned block whose source cannot be edited. */
export const managedBlock = (id: string, overrides: Partial<Omit<WirePromptBlock, "body">> & { body?: string | null } = {}) => wireBlock(id, { ownership: "framework", revision: null, capabilities: { can_edit: false, can_remove: false, can_reorder: false, can_duplicate: false, can_change_placement: false }, ...overrides });
/** A block the runtime fills in: it has no stored source. */
export const runtimeBlock = (id: string, overrides: Partial<WirePromptBlock> = {}) => managedBlock(id, { source_kind: "managed_runtime", type: "dynamic", block_type: "dynamic", mode: "real_time", scope: "turn", ...overrides, body: null });


export function seedPrompt(state: WireState, agentId: string, input: { blocks: WirePromptBlock[]; blockIds?: string[]; revision?: number }): WirePromptState {
  const ids = (input.blockIds ?? input.blocks.map(block => block.id)).filter(id => input.blocks.find(block => block.id === id)?.capabilities.can_remove !== false);
  const prompt: WirePromptState = { config: { agent_name: state.configs[agentId]?.name ?? "agent", prompt_block_ids: [...ids], effective_prompt_block_ids: [...ids], scope: "tenant_default", configuration_source: "user", revision: input.revision ?? 7, catalog_revision: catalogRevision, last_updated: "2026-11-08T00:00:00Z" }, blocks: input.blocks };
  state.prompts.set(agentId, prompt);
  try { return holdAsCore(prompt, { strict: true }); }
  catch (error) { throw new Error(`seedPrompt: ${(error as Error).message}`); }
}
/** The block catalog changed (a block was created or edited): its revision, a 64-character hex digest, is a new one. */
export function nextCatalogRevision(prompt: WirePromptState) {
  const current = prompt.config.catalog_revision, count = parseInt(current.slice(-8), 16);
  prompt.config.catalog_revision = current.slice(0, -8) + ((Number.isNaN(count) ? 0 : count) + 1 >>> 0).toString(16).padStart(8, "0").slice(-8);
}
/**
 * What another session's Prompt Builder save leaves behind: a new selection (and catalog), and the
 * next revision. As in `seedPrompt`, a block that cannot be removed is not kept in the selection, and
 * what is left must be a selection Core accepts: that save went through Core too.
 */
export function builderSaved(prompt: WirePromptState, change: { blockIds?: string[]; add?: WirePromptBlock[] }) {
  holdAsCore(prompt);
  if (change.add) { prompt.blocks.push(...change.add);nextCatalogRevision(prompt); }
  if (change.blockIds) {
    const ids = change.blockIds.filter(id => prompt.blocks.find(block => block.id === id)?.capabilities.can_remove !== false), refused = promptSelectionError(prompt.blocks, ids);
    if (refused) throw new Error(`builderSaved: Core would not hold this selection. ${refused.detail}`);
    prompt.config.prompt_block_ids = [...ids];prompt.config.effective_prompt_block_ids = [...ids];
  }
  prompt.config.revision++;
}
/** What another session's instruction save leaves behind: new text, the block's next revision and the next prompt revision. */
export function instructionsSavedElsewhere(prompt: WirePromptState, body: string) {
  const block = prompt.blocks.find(item => item.id === instructionsBlockId);
  if (!block) throw new Error("This prompt has no instructions block.");
  block.body = body;block.revision = (block.revision ?? 0) + 1;prompt.config.revision++;nextCatalogRevision(prompt);
}
/** Pins the published prompt text for an agent, per invocation mode. */
export function seedPublishedPrompt(state: WireState, agentId: string, text: Partial<Record<Mode, string>>) {
  const byAgent = published.get(state) ?? new Map<string, Partial<Record<Mode, string>>>();
  byAgent.set(agentId, { ...byAgent.get(agentId), ...text });published.set(state, byAgent);
}

/** The default blocks offered before an agent exists, and the ones a new agent includes by default, in order. */
const defaults = new WeakMap<WireState, { blocks: WirePromptBlock[]; blockIds?: string[] }>();
/** Prospective preview text a test pinned. Without one, the draft's identity and the selected blocks' bodies are joined. */
const prospective = new WeakMap<WireState, string>();
/** Core's order of the parts of a prompt (framework/prompts/catalog.py PROMPT_BLOCK_LANE_ORDER). */
const laneOrder = ["agent_instructions", "conversation_context", "user_turn_context", "reminders"];
/** Core lists a block without an `order` after the ordered ones of its part (catalog.py: none counts as 10000). */
const unordered = 10_000;
/** Core refuses a block body longer than this (app/endpoints/shared.py PROMPT_BLOCK_BODY_MAX_CHARS). */
export const blockBodyMaxLength = 64_000;
const bodyTooLong = (body: unknown) => typeof body === "string" && Array.from(body).length > blockBodyMaxLength;
/**
 * A catalog as Core lists it (`build_prompt_block_catalog`, `assign_prompt_block_slots`). A block's
 * part of the prompt is never stored: it follows from its type, message and tags (`laneOf`,
 * ./prompt-builder.ts). The catalog is sorted by part, then `order` (none counts as 10000), then ID,
 * and each part is cut into slots at every block that cannot be reordered. Reorderable blocks
 * between two such anchors share `<lane>:<n>`; an anchor is `<lane>:locked:<id>`. The blocks given
 * are not changed.
 */
export function coreCatalog(blocks: readonly WirePromptBlock[]): WirePromptBlock[] {
  const rank = (block: WirePromptBlock) => (block.order as number | null) ?? unordered, next = new Map<string, number>();
  const ordered = blocks.map(block => ({ ...block, lane: laneOf(block) as string })).sort((left, right) => laneOrder.indexOf(left.lane) - laneOrder.indexOf(right.lane) || rank(left) - rank(right) || (left.id < right.id ? -1 : left.id > right.id ? 1 : 0));
  return ordered.map(block => {
    const index = next.get(block.lane) ?? 0;
    if (block.capabilities.can_reorder) return { ...block, slot_id: `${block.lane}:${index}`, slot_index: index };
    next.set(block.lane, index + 1);
    return { ...block, slot_id: `${block.lane}:locked:${block.id}`, slot_index: index };
  });
}
/**
 * Seeds `GET /api/v1/agent/prompts/block-defaults`: the catalog `blocks` and the default selection
 * `blockIds` in order. Build the blocks with `builderBlock` / `requiredBlock` (./prompt-builder.ts),
 * which give a block the type, message and tags of its part of the prompt. A block's `order` is its
 * place in `blocks`; one seeded with `order: null` has none, as Core's own registered blocks and
 * every created block have none, and sorts by ID after the ordered blocks of its part. Without
 * `blockIds`, Core's default: every enabled block that can be removed, in catalog order (a block
 * that cannot be removed is in every prompt and never named). Unseeded, the main agent's blocks are offered.
 */
export function seedPromptDefaults(state: WireState, input: { blocks: WirePromptBlock[]; blockIds?: string[] }) {
  const blocks = input.blocks.map((block, index) => ({ ...block, order: (block.order as number | null) === null ? null as never : index }));
  defaults.set(state, { blocks, ...(input.blockIds ? { blockIds: [...input.blockIds] } : {}) });
}
/** The default catalog, with Core's order and slots, and the default selection. */
export function promptDefaults(state: WireState) {
  const seeded = defaults.get(state), blocks = coreCatalog(seeded?.blocks ?? state.prompts.get(state.roots[0]?.id ?? "")?.blocks ?? []);
  return { blocks, blockIds: seeded?.blockIds ?? blocks.filter(block => block.capabilities.can_remove && block.enabled !== false).map(block => block.id) };
}
/** Pins the text every prospective preview answers with. */
export function seedProspectivePreview(state: WireState, text: string) { prospective.set(state, text); }


export const prospectivePreviewPath = "/api/v1/agent/prompts/prospective-full-preview";
const resourceKinds = [["tool_ids", "tool", "Tools", "tools"], ["skill_ids", "skill", "Skills", "skills"], ["artifact_type_ids", "artifact", "Artifacts", "artifactTypes"], ["knowledge_base_ids", "knowledge base", "Knowledge bases", "knowledgeBases"]] as const;
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === "string");
const optionalText = (value: unknown) => value === undefined || value === null || typeof value === "string";
export type ProspectivePreviewResult = { status: number; detail: string | { message: string; error: string } } | { preview: Record<string, unknown> };
/** The default catalog with the blocks these create mutations add, in Core's order and slots. A created block replaces a default one of the same ID. */
function draftCatalog(state: WireState, mutations: readonly Mutation[]): WirePromptBlock[] {
  const created = mutations.filter(mutation => mutation.action === "create" && typeof mutation.block_id === "string").map(mutation => wireBlock(mutation.block_id!, { label: mutation.block_id === instructionsBlockId ? "Instructions" : mutation.block_id!, body: mutation.body ?? "", description: mutation.description ?? "", type: mutation.block_type ?? "static", block_type: mutation.block_type ?? "static", message: mutation.message ?? "system", mode: mutation.mode ?? "cached", scope: mutation.scope ?? "conversation", tags: mutation.tags ?? [], enabled: mutation.enabled !== false, ownership: "agent", order: mutation.order ?? null } as never));
  const ids = new Set(created.map(block => block.id));
  return coreCatalog([...promptDefaults(state).blocks.filter(block => !ids.has(block.id)), ...created]);
}
/** The prompt Core composes from a selection (`project_prompt_composition`): every enabled block that cannot be removed at its place, and each slot's selected blocks where that slot first comes. */
function projectComposition(catalog: readonly WirePromptBlock[], ids: readonly string[]): WirePromptBlock[] {
  const emitted = new Set<string>(), projected: WirePromptBlock[] = [];
  for (const block of catalog) {
    if (block.enabled === false) continue;
    if (!block.capabilities.can_remove) { projected.push(block);continue; }
    if (emitted.has(block.slot_id)) continue;
    emitted.add(block.slot_id);
    projected.push(...ids.map(id => catalog.find(item => item.id === id)!).filter(item => item.slot_id === block.slot_id));
  }
  return projected;
}

export function createPromptRefusal(state: WireState, body: Record<string, unknown>): { status: number; detail: string } | null {
  const mutations = body.block_mutations === undefined || body.block_mutations === null ? null : body.block_mutations as Mutation[];
  if (body.prompt_block_ids === undefined || body.prompt_block_ids === null) return mutations ? { status: 422, detail: "block_mutations require prompt_block_ids" } : null;
  if (mutations && !Array.isArray(mutations)) return { status: 422, detail: "block_mutations must be a list" };
  for (const mutation of mutations ?? []) {
    if (mutation.action !== "create" || !mutation.block_id || typeof mutation.body !== "string") return { status: 422, detail: "Invalid prompt block mutation" };
    if (bodyTooLong(mutation.body)) return { status: 422, detail: `body: String should have at most ${blockBodyMaxLength} characters` };
  }
  const unselected = (mutations ?? []).map(mutation => mutation.block_id!).filter(id => !(Array.isArray(body.prompt_block_ids) && body.prompt_block_ids.includes(id))).sort();
  if (unselected.length) return { status: 422, detail: `Created prompt blocks must be selected in prompt_block_ids: [${unselected.map(id => `'${id}'`).join(", ")}]` };
  return promptSelectionError(draftCatalog(state, mutations ?? []), body.prompt_block_ids);
}
export function composeProspectivePreview(state: WireState, body: Record<string, unknown>): ProspectivePreviewResult {
  const invalid = (detail: string, status = 422): ProspectivePreviewResult => ({ status, detail });
  if (typeof body.name !== "string" || !body.name.trim() || typeof body.description !== "string") return invalid("Invalid prospective prompt preview");
  for (const [key, allowed] of [["voice", VOICES], ["style", STYLES], ["verbosity", VERBOSITIES]] as const) if (typeof body[key] !== "string" || !(allowed as readonly string[]).includes(body[key] as string)) return invalid(`Invalid ${key}`);
  if (body.invocation_mode !== "direct" && body.invocation_mode !== "delegated") return invalid("Invalid invocation_mode");
  if (!optionalText(body.message) || !optionalText(body.client_timezone)) return invalid("Invalid prospective prompt preview");
  const draft = body.prompt_config as { prompt_block_ids?: unknown; block_mutations?: unknown } | null | undefined;
  const ids = draft?.prompt_block_ids, mutations = (draft?.block_mutations ?? []) as Mutation[];
  if (!strings(ids) || ids.length > 25 || !Array.isArray(mutations)) return invalid("Invalid prompt configuration");
  for (const mutation of mutations) {
    if (mutation.action !== "create") return invalid("Only create block mutations are valid for a prospective preview");
    if (bodyTooLong(mutation.body)) return invalid(`body: String should have at most ${blockBodyMaxLength} characters`);
    if (!mutation.block_id || [mutation.body, mutation.description, mutation.message, mutation.mode, mutation.scope].some(field => typeof field !== "string") || mutation.block_type !== "static" && mutation.block_type !== "dynamic" || !strings(mutation.tags)) return invalid("Invalid prompt block mutation");
  }
  const created = new Map(mutations.map(mutation => [mutation.block_id!, mutation]));
  if (created.size !== mutations.length) return invalid("block_mutations contains duplicate block ids");
  if ([...created.keys()].some(id => !ids.includes(id))) return invalid("Created prompt blocks must be selected in prompt_block_ids");
  // Selected resources must exist, as Core checks before it builds the prompt.
  const resources: string[] = [];
  for (const [key, label, title, catalog] of resourceKinds) {
    const selected = body[key] ?? [];
    if (!strings(selected)) return invalid(`${key} must be an array of strings`);
    const rows = state.catalogs[catalog] as { id?: unknown; name?: unknown; label?: unknown }[];
    const missing = selected.filter(id => !rows.some(row => row.id === id));
    if (missing.length) return invalid(`Selected ${label} ids are unavailable: ${missing.join(", ")}`, 400);
    if (selected.length) resources.push(`${title}: ${selected.map(id => { const row = rows.find(item => item.id === id)!;return String(row.label || row.name); }).join(", ")}.`);
  }
  // Core's rules for the selection, against the default catalog plus the blocks this draft creates.
  const catalog = draftCatalog(state, mutations), refusal = promptSelectionError(catalog, ids);
  // Core's preview (app/endpoints/prompts.py) answers both with 400: the ID list's own form is checked with the
  // mutations (`preview_tenant_prompt_state`), the rest when the selection is projected onto the catalog.
  if (refusal) return { status: 400, detail: { message: /^prompt_block_ids at index|^duplicate prompt_block_ids/.test(refusal.detail) ? "Invalid prompt block mutation" : "Invalid prompt composition", error: refusal.detail } };
  const assigned = projectComposition(catalog, ids).map(block => {
    const mutation = created.get(block.id);
    return { block_id: block.id, label: block.label, body: block.body as string | null, user: block.message === "user", enabled: mutation ? mutation.enabled !== false : true };
  });
  const rendered = assigned.filter(block => block.enabled && block.body !== null && block.body !== "");
  const system = [
    `You are ${body.name}. ${body.description}`.trim(), `Voice: ${body.voice}. Style: ${body.style}. Verbosity: ${body.verbosity}.`,
    ...(body.invocation_mode === "delegated" ? ["Invoked by another agent."] : []), ...resources,
    ...rendered.filter(block => !block.user).map(block => block.body!),
  ].join("\n\n");
  const messages = [...rendered.filter(block => block.user).map(block => ({ role: "user", content: block.body })), ...(typeof body.message === "string" ? [{ role: "user", content: body.message }] : [])];
  // AgentPromptFullPreview
  return { preview: { system_prompt: prospective.get(state) ?? system, messages, tokens_estimated: 0, assigned_blocks: assigned.map(block => ({ block_id: block.block_id, label: block.label })), rendered_blocks: rendered.map(block => ({ block_id: block.block_id, body: block.body })), invocation_mode: body.invocation_mode, unavailable_sections: [] } };
}

/** What the shared block held before this agent's first edit made its own copy: what a `reset` brings back. */
const sharedBaselines = new WeakMap<WirePromptBlock, Partial<WirePromptBlock>>();
type Mutation = { action?: string; block_id?: string; expected_revision?: number | null; body?: string | null; description?: string | null; block_type?: string; message?: string | null; mode?: string | null; scope?: string | null; tags?: string[] | null; order?: number | null; enabled?: boolean | null };
const blocksList = (prompt: WirePromptState) => ({ blocks: prompt.blocks, prompt_block_ids: prompt.blocks.map(block => block.id), catalog_revision: prompt.config.catalog_revision, available_inputs: (prompt as { availableInputs?: unknown[] }).availableInputs ?? [], available_categories: [] });

export const instructionsDomain: WireDomain = {
  name: "instructions",
  handle(request) {
    const { method, body, state, target } = request;
    if (request.path === "/api/v1/agent/prompts/block-defaults" && method === "GET") {
      const { blocks, blockIds } = promptDefaults(state);
      // AgentPromptBlocksList
      return request.reply({ blocks, prompt_block_ids: blockIds, catalog_revision: catalogRevision, available_inputs: [], available_categories: [] });
    }
    // The prospective preview of an agent that does not exist: Core builds it from the request alone and saves nothing.
    if (request.path === prospectivePreviewPath && method === "POST") {
      const result = composeProspectivePreview(state, body);
      if ("preview" in result) return request.reply(result.preview);
      return typeof result.detail === "string" ? request.fail(result.status, result.detail) : request.reply({ detail: result.detail }, result.status);
    }
    if (!target) return undefined;
    const prompt = state.prompts.get(target.id);
    if (!prompt) return undefined;
    // A prompt no test seeded (the fixture's own, or a created agent's) is held as Core holds one from its first use.
    if (target.rest.startsWith("/prompts/")) holdAsCore(prompt);
    if (target.rest === "/prompts/config" && method === "GET") return request.reply(prompt.config);
    if (target.rest === "/prompts/config" && method === "PUT") {
      const ids = body.prompt_block_ids, mutations = (body.block_mutations ?? []) as Mutation[];
      if (!Array.isArray(ids) || ids.some(id => typeof id !== "string") || !Array.isArray(mutations)) return request.fail(422, "Invalid prompt configuration");
      // Core, in its order. First the request model (FastAPI answers 422 before the endpoint runs): a body over the limit, and what `mutationRefusal` reports as 422.
      for (const mutation of mutations) if (bodyTooLong(mutation.body)) return request.fail(422, `body: String should have at most ${blockBodyMaxLength} characters`);
      const rule = (prompt as { selectionRule?: (ids: string[], mutations: object[]) => { status: number; detail: string } | null }).selectionRule;
      const refused = rule?.(ids as string[], mutations) ?? null;
      if (refused?.status === 422) return request.fail(refused.status, refused.detail);
      // Then `_save_and_persist` (app/endpoints/prompts.py): the catalog's revision, 409.
      if (body.expected_catalog_revision !== prompt.config.catalog_revision) return request.fail(409, "Prompt catalog revision conflict");
      // Then the block mutations (400 "Invalid prompt block mutation") and the selection (400 "Invalid prompt composition"), by Core's rules (./prompt-builder.ts, ./prompt-rules.ts).
      if (refused) return request.fail(refused.status, refused.detail);
      // Then, inside the publish (framework/database/postgresql.py), the prompt's revision and each block's: 409.
      if (body.expected_revision !== prompt.config.revision) return request.fail(409, "Prompt configuration revision conflict");
      const find = (id: unknown) => prompt.blocks.find(block => block.id === id);
      /** Core keeps one row per agent that edited a block: this agent's own copy, if `ownership` is "agent". */
      const owned = (block: WirePromptBlock) => block.ownership === "agent";
      for (const mutation of mutations) {
        const block = find(mutation.block_id), expected = mutation.expected_revision ?? null;
        if (mutation.action === "create" || !block) continue;
        // The agent's own copy is versioned: its revision is required (a reset always acts on that copy). A shared block has none of this agent's to check, but a revision that is sent must be the shared block's.
        if (owned(block) || mutation.action === "reset" ? expected !== block.revision : expected !== null && expected !== block.revision) return request.fail(409, "Prompt block revision conflict");
      }
      if (request.writesEnabled) {
        let changed = false;
        /** The fields of a block an update may set, as Core's publish compares and writes them. */
        const fields = (mutation: Mutation, block: WirePromptBlock) => ({
          body: typeof mutation.body === "string" ? mutation.body : block.body, description: typeof mutation.description === "string" ? mutation.description : block.description,
          message: mutation.message ?? block.message, mode: mutation.mode ?? block.mode, scope: mutation.scope ?? block.scope, tags: mutation.tags ?? block.tags,
          order: mutation.order === undefined ? block.order : mutation.order as never, enabled: mutation.enabled ?? block.enabled,
        });
        for (const mutation of mutations) {
          if (mutation.action === "create") {
            // A created block has no `order` unless its mutation gives one, and its name is derived from its ID.
            prompt.blocks.push(wireBlock(mutation.block_id!, { body: mutation.body!, description: mutation.description ?? "", type: mutation.block_type ?? "static", block_type: mutation.block_type ?? "static", message: mutation.message ?? "system", mode: mutation.mode ?? "cached", scope: mutation.scope ?? "conversation", tags: mutation.tags ?? [], ownership: "agent", owner_agent_id: target.id, revision: 1, order: (mutation.order ?? null) as never, has_shared_baseline: false, lane: mutation.block_id === instructionsBlockId ? "agent_instructions" : "conversation_context" } as Partial<WirePromptBlock>));
            changed = true;
            continue;
          }
          const block = find(mutation.block_id)!;
          if (mutation.action === "reset") {
            // The agent's copy is retired and the shared block shows through again, as it was.
            Object.assign(block, sharedBaselines.get(block) ?? {}, { ownership: "tenant", owner_agent_id: null });
            sharedBaselines.delete(block);changed = true;
            continue;
          }
          const next = fields(mutation, block);
          if (!owned(block)) {
            // The first edit by this agent: the shared block is left as it is, and the agent gets its own copy at revision 1.
            sharedBaselines.set(block, { ...fields({}, block), revision: block.revision });
            Object.assign(block, next, { ownership: "agent", owner_agent_id: target.id, revision: 1, has_shared_baseline: true });
            changed = true;
            continue;
          }
          // An edit that changes nothing is not a new revision.
          if (JSON.stringify(next) === JSON.stringify(fields({}, block))) continue;
          Object.assign(block, next, { revision: (block.revision ?? 0) + 1 });
          changed = true;
        }
        if (changed) nextCatalogRevision(prompt);
        // A publish that changes neither a block nor the selection is not a new revision of the prompt.
        const sameSelection = prompt.config.prompt_block_ids.length === ids.length && prompt.config.prompt_block_ids.every((id, index) => id === ids[index]);
        prompt.config.prompt_block_ids = [...ids as string[]];prompt.config.effective_prompt_block_ids = [...ids as string[]];
        if (changed || !sameSelection) prompt.config.revision++;
      }
      return request.reply(prompt.config);
    }
    if (target.rest === "/prompts/blocks" && method === "GET") return request.reply(blocksList(prompt));
    // The published prompt: the saved configuration, never a draft. A request that carries a draft is left to the Prompt Builder handlers.
    if (target.rest === "/prompts/full-preview" && method === "POST" && (body.prompt_config === null || body.prompt_config === undefined)) {
      const mode: Mode = body.invocation_mode === "delegated" ? "delegated" : "direct";
      const blocks = prompt.config.effective_prompt_block_ids.map(id => prompt.blocks.find(block => block.id === id)).filter(block => block !== undefined);
      const pinned = published.get(state)?.get(target.id)?.[mode];
      // AgentPromptFullPreview
      return request.reply({ system_prompt: pinned ?? blocks.map(block => block.body ?? "").filter(Boolean).join("\n\n"), messages: [], tokens_estimated: 0, assigned_blocks: blocks.map(block => ({ block_id: block.id, label: block.label })), rendered_blocks: blocks.filter(block => block.body !== null).map(block => ({ block_id: block.id, body: block.body })), invocation_mode: mode, unavailable_sections: [] });
    }
    return undefined;
  },
};
