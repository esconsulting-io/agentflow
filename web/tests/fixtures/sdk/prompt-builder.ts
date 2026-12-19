// Synthetic Core wire handlers: Prompt Builder block detail and draft previews. Owner: P10, then P11 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// The saved prompt configuration (`GET`/`PUT …/prompts/config`) and the block catalog
// (`GET …/prompts/blocks`) are answered by ./instructions.ts (P09). This module adds:
//   - `POST …/prompts/preview`: an AgentPromptPreview of a draft selection. As in the Core checkout,

//   - `POST …/prompts/full-preview` with a draft (`prompt_config`): an AgentPromptFullPreview of the
//     draft with its `block_mutations` applied in memory, as Core's `preview_tenant_prompt_state`
//     does. It never changes saved state. (The published prompt, `prompt_config: null`, is answered
//     by ./instructions.ts.)
//   - seed helpers for a prompt whose lanes, slots, catalog order and effective composition follow
//     Core's own rules, and the rules by which Core refuses a selection or a block mutation
//     (registered with the PUT handler in ./instructions.ts; the selection rules themselves are
//     ./prompt-rules.ts, shared with creation).
import type { WireDomain } from "./types.ts";
import type { WirePromptBlock, WirePromptState, WireState } from "./state.ts";
import { seedPrompt, unsetOrder, wireBlock } from "./instructions.ts";
import { promptSelectionError } from "./prompt-rules.ts";

export type Lane = "agent_instructions" | "conversation_context" | "user_turn_context" | "reminders";
/** What the synthetic preview renders for a block the runtime fills in. The page cannot assemble this itself, so it tells AgentFlow's preview from the local one. */
export const renderedRuntime = (label: string) => `[${label}: resolved when the agent runs]`;

// ---- Core's own rules, from the Core checkout (framework/prompts/catalog.py and configuration.py, read 2026-11-15).
// The checkout may not match deployed Core; nothing here is connected verification. ----
const lanes: readonly Lane[] = ["agent_instructions", "conversation_context", "user_turn_context", "reminders"];
type Placed = Pick<WirePromptBlock, "block_type" | "message" | "tags">;
/** Core `prompt_block_lane`: a block's lane follows from its type, message and tags; it is never stored. */
export const laneOf = (block: Placed): Lane => block.message === "system" && block.block_type === "static" ? "agent_instructions" : block.message === "system" ? "conversation_context" : block.tags.includes("reminder") ? "reminders" : "user_turn_context";
/** The IDs a prompt was seeded with. A block created by a save is not among them and has no `order`, as in Core. */
const seededIds = new WeakMap<WirePromptState, Set<string>>();
/**
 * Core `build_prompt_block_catalog` and `assign_prompt_block_slots`: the catalog is ordered by lane,
 * then `order` (none counts as 10000), then ID; within a lane, blocks that cannot be reordered are
 * anchors that split it into slots. Reorderable blocks of one segment share `<lane>:<n>`; an anchor
 * is `<lane>:locked:<id>`.
 */
function placeBlocks(prompt: WirePromptState, blocks: WirePromptBlock[]): WirePromptBlock[] {
  const seeded = seededIds.get(prompt), rank = (block: WirePromptBlock) => block.order ?? 10_000;
  for (const block of blocks) {
    (block as { lane: string }).lane = laneOf(block);
    if (seeded && !seeded.has(block.id)) (block as { order: number | null }).order = null;
  }
  blocks.sort((a, b) => lanes.indexOf(a.lane as Lane) - lanes.indexOf(b.lane as Lane) || rank(a) - rank(b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const next = new Map<string, number>();
  for (const block of blocks) {
    const index = next.get(block.lane) ?? 0;
    block.slot_index = index;
    if (block.capabilities.can_reorder) block.slot_id = `${block.lane}:${index}`;
    else { block.slot_id = `${block.lane}:locked:${block.id}`;next.set(block.lane, index + 1); }
  }
  return blocks;
}
/**
 * Core `project_prompt_composition`, after its checks (./prompt-rules.ts): the effective prompt of a
 * selection. Every enabled block that cannot be removed is in it, at its own place; each slot's
 * selected blocks come where the slot's first block is.
 */
function project(blocks: readonly WirePromptBlock[], selection: readonly string[]): string[] {
  const byId = new Map(blocks.map(block => [block.id, block])), ids: string[] = [], emitted = new Set<string>();
  for (const block of blocks) {
    if (!block.enabled) continue;
    if (!block.capabilities.can_remove) { ids.push(block.id);continue; }
    if (!emitted.has(block.slot_id)) { ids.push(...selection.filter(id => byId.get(id)?.slot_id === block.slot_id));emitted.add(block.slot_id); }
  }
  return ids;
}
type Mutation = { action?: string; block_id?: string; expected_revision?: number | null; body?: string | null; description?: string | null; block_type?: string; message?: string | null; mode?: string | null; scope?: string | null; tags?: string[] | null; order?: number | null; enabled?: boolean | null };
/** The catalog as a draft would leave it: every staged `create` is a block of its own, placed as Core would place it, and every staged `update` text is laid over its block. */
function draftCatalog(prompt: WirePromptState, mutations: readonly Mutation[]): WirePromptBlock[] {
  const created = mutations.filter(mutation => mutation.action === "create" && mutation.block_id && !prompt.blocks.some(block => block.id === mutation.block_id))
    .map(mutation => wireBlock(mutation.block_id!, { body: mutation.body ?? "", description: mutation.description ?? "", block_type: mutation.block_type ?? "static", type: mutation.block_type ?? "static", message: mutation.message ?? "system", mode: mutation.mode ?? "cached", scope: mutation.scope ?? "conversation", tags: mutation.tags ?? [], ownership: "agent", order: null } as never));
  const updated = new Map(mutations.filter(mutation => mutation.action === "update" && typeof mutation.body === "string").map(mutation => [mutation.block_id, mutation.body as string]));
  return placeBlocks(prompt, [...prompt.blocks.map(block => updated.has(block.id) ? { ...block, body: updated.get(block.id)! } : { ...block }), ...created]);
}
/**
 * Why Core would refuse this draft's selection, or null: the shared rules (./prompt-rules.ts) against
 * the catalog as the draft would leave it. In the Core checkout (app/endpoints/prompts.py) the
 * saved-agent save and the draft preview answer a refused selection 400 with
 * `{ message: "Invalid prompt composition", error }`; the create request answers 422 with the reason
 * alone (app/endpoints/subagents.py), which is what the shared function returns.
 */
export function selectionRefusal(prompt: WirePromptState, ids: unknown, mutations: readonly Mutation[] = []): { status: number; detail: string } | null {
  const refused = promptSelectionError(draftCatalog(prompt, mutations), ids);
  return refused ? { status: 400, detail: `Invalid prompt composition: ${refused.detail}` } : null;
}

// ---- Core's rules for a block mutation (the Core checkout, read 2026-11-16; it may not match deployed Core).
//   app/endpoints/shared.py                      PromptBlockCreateMutation / PromptBlockUpdateMutation: the request model, 422
//   framework/prompts/block_registry.py          validate_prompt_block_name, validate_prompt_block_placement
//   framework/prompts/user_templates.py          validate_user_prompt_template, USER_PROMPT_TEMPLATE_INPUTS
//   framework/services/prompt_config_service.py  _materialize_block_mutations: 400 "Invalid prompt block mutation"
/** The runtime values a dynamic template may use, as `GET …/prompts/blocks` lists them (`available_inputs`, the SDK's PromptTemplateInput). Core's own six. */
export const coreTemplateInputs = [
  { name: "agent_name", placeholder: "{{ agent_name }}", description: "Canonical runtime name of the selected agent.", availability: "always", sensitive: false },
  { name: "tenant_name", placeholder: "{{ tenant_name }}", description: "Current user's company or tenant display name.", availability: "contextual", sensitive: true },
  { name: "user_id", placeholder: "{{ user_id }}", description: "Authenticated user's canonical subject identifier.", availability: "always", sensitive: true },
  { name: "client_timezone", placeholder: "{{ client_timezone }}", description: "Client timezone supplied for the current request.", availability: "contextual", sensitive: false },
  { name: "user_name", placeholder: "{{ user_name }}", description: "Current user's display name.", availability: "contextual", sensitive: true },
  { name: "user_email", placeholder: "{{ user_email }}", description: "Current user's email address.", availability: "contextual", sensitive: true },
] as const;
export type WireTemplateInput = { name: string; placeholder: string; description: string; availability: "always" | "contextual"; sensitive: boolean };
/** Core: a block body is at most 64,000 characters (shared.py), a block ID 128, a description 1,024; a dynamic template 32,768 (user_templates.py). */
export const blockLimits = { body: 64_000, template: 32_768, id: 128, description: 1024 } as const;
const reservedNames = ["request_context", "system_reminders", "system_events"];
const templateVariables = new Set(coreTemplateInputs.map(input => input.name as string));
/**
 * Core `validate_user_prompt_template`, as far as a stand-in without Jinja can follow it: the
 * template must parse, and may hold text, comments, `{% raw %}` and output of one plain name or
 * constant (optionally in parentheses, with whitespace control). Returns Core's kind of reason, or
 * the names it outputs. Checked against Core's own answers for the review's inputs in
 * tests/agents-p11-prompt-block.test.ts.
 */
export function templateVerdict(body: string): { error: string } | { names: string[] } {
  const names: string[] = [];
  let at = 0;
  while (at < body.length) {
    const found = body.slice(at).search(/\{[{%#]/);
    if (found < 0) break;
    const start = at + found, kind = body[start + 1];
    if (kind === "#") { const end = body.indexOf("#}", start + 2);if (end < 0) return { error: "Invalid prompt template: Missing end of comment tag" };at = end + 2;continue; }
    if (kind === "%") {
      const end = body.indexOf("%}", start + 2);
      if (end < 0) return { error: "Invalid prompt template: unexpected end of template" };
      const tag = body.slice(start + 2, end).replace(/^[-+]/, "").replace(/-$/, "").trim();
      if (tag !== "raw") return { error: `Prompt templates cannot use ${tag.split(/\s+/)[0].replace(/^./, first => first.toUpperCase()) || "Tag"}` };
      const close = /\{%[-+]?\s*endraw\s*-?%\}/g;
      close.lastIndex = end + 2;
      const closed = close.exec(body);
      if (!closed) return { error: "Invalid prompt template: Missing end of raw directive" };
      at = closed.index + closed[0].length;continue;
    }
    let code = "", quote = "", end = -1, strings = 0;
    for (let index = start + 2; index < body.length; index++) {
      const character = body[index];
      if (quote) { if (character === "\\") index++;else if (character === quote) { quote = "";strings++;code += " S "; } continue; }
      if (character === "'" || character === '"') { quote = character;continue; }
      if (character === "}" && body[index + 1] === "}") { end = index;break; }
      code += character;
    }
    if (end < 0) return { error: "Invalid prompt template: unexpected end of template, expected 'end of print statement'." };
    let expression = code.replace(/^[-+]/, "").replace(/-$/, "").trim();
    while (/^\(.*\)$/.test(expression)) expression = expression.slice(1, -1).trim();
    if (!expression || /[{}]/.test(expression)) return { error: "Invalid prompt template: unexpected 'end of print statement'" };
    if (expression === "S" && strings === 1 || /^\d+(\.\d+)?$/.test(expression) || ["true", "false", "none", "True", "False", "None"].includes(expression)) { at = end + 2;continue; }
    if (expression === "not") return { error: "Invalid prompt template: unexpected 'end of print statement'" };
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(expression)) return { error: `Prompt templates cannot use ${expression.includes("|") ? "Filter" : /\w\s*\(/.test(expression) ? "Call" : expression.includes("[") ? "Getitem" : expression.includes(".") ? "Getattr" : expression.includes("~") ? "Concat" : / if /.test(expression) ? "CondExpr" : "Expr"}` };
    names.push(expression);
    at = end + 2;
  }
  return { names };
}
/**
 * Why Core would refuse these block mutations, or null. The request model answers 422 (the detail
 * here is one line; Core's is a list of validation errors). What the service finds while applying
 * them answers 400 `{ message: "Invalid prompt block mutation", error }`.
 */
export function mutationRefusal(prompt: WirePromptState, mutations: readonly Mutation[]): { status: number; detail: string } | null {
  const model = (detail: string) => ({ status: 422, detail }), service = (detail: string) => ({ status: 400, detail: `Invalid prompt block mutation: ${detail}` });
  if (mutations.length > 25) return model("block_mutations cannot contain more than 25 entries");
  if (new Set(mutations.map(mutation => mutation.block_id)).size !== mutations.length) return model("block_mutations contains duplicate block ids");
  for (const mutation of mutations) {
    const id = mutation.block_id;
    if (typeof id !== "string" || !id) return model("prompt block name cannot be empty");
    if (id.length > blockLimits.id) return model(`block_id should have at most ${blockLimits.id} characters`);
    if (reservedNames.includes(id)) return model(`Prompt block name '${id}' is reserved for a context surface envelope`);
    if (!/^[a-z_][a-z0-9_]*$/.test(id)) return model(`Invalid prompt block name '${id}'. Names must be XML-tag-compatible lowercase letters, digits, and underscores, and may not start with a digit.`);
    if (mutation.action === "reset") {
      // Core `_materialize_block_mutations`: a reset needs this agent's own copy of a block that also has a shared one to fall back to.
      const own = prompt.blocks.find(item => item.id === id);
      if (!own || own.ownership !== "agent") return service(`Prompt block '${id}' has no agent override to reset`);
      if (!own.has_shared_baseline) return service(`Prompt block '${id}' has no shared baseline`);
      continue;
    }
    if (mutation.action !== "create" && mutation.action !== "update") return model("prompt block mutation action must be create, update, or reset");
    const creating = mutation.action === "create";
    if (creating) {
      if (mutation.block_type !== "static" && mutation.block_type !== "dynamic") return model("block_type must be 'static' or 'dynamic'");
      if (typeof mutation.body !== "string" || typeof mutation.description !== "string" || !Array.isArray(mutation.tags)) return model("body, description and tags are required");
      if (mutation.message !== "system" && mutation.message !== "user") return model("message must be 'system' or 'user'");
      if (mutation.mode !== "cached" && mutation.mode !== "real_time") return model("mode must be 'cached' or 'real_time'");
      if (mutation.scope !== "conversation" && mutation.scope !== "turn") return model("scope must be 'conversation' or 'turn'");
    }
    if (typeof mutation.body === "string" && !mutation.body.trim()) return model("Prompt block body cannot be blank");
    if (typeof mutation.body === "string" && mutation.body.length > blockLimits.body) return model(`body should have at most ${blockLimits.body} characters`);
    if (typeof mutation.description === "string" && mutation.description.length > blockLimits.description) return model(`description should have at most ${blockLimits.description} characters`);
    if (creating || mutation.scope != null || mutation.message != null) {
      if (!creating && (mutation.scope == null || mutation.message == null)) return model("Prompt block update must provide scope and message together");
      if (mutation.scope === "turn" && mutation.message === "system") return model(`prompt block message must be 'user' when scope is 'turn' for block '${id}'`);
    }
    if (creating && mutation.block_type === "static" && mutation.message !== "system") return model("Static literal blocks must use the system message lane");
    if (creating && mutation.block_type === "static" && mutation.scope !== "conversation") return model("Static literal blocks must use conversation scope");
    const block = prompt.blocks.find(item => item.id === id);
    if (creating && block) return service(`Prompt block '${id}' already exists`);
    if (!creating && !block) return service(`Prompt block '${id}' does not exist`);
    if (!creating && block && !block.capabilities.can_edit) return service(`Prompt block '${id}' is managed and cannot be edited`);
    const type = creating ? mutation.block_type : block!.block_type, body = typeof mutation.body === "string" ? mutation.body : block?.body ?? "";
    if (type === "dynamic") {
      if (body.length > blockLimits.template) return service(`Prompt template body exceeds ${blockLimits.template} characters`);
      const verdict = templateVerdict(body);
      if ("error" in verdict) return service(verdict.error);
      const unknown = [...new Set(verdict.names.filter(name => !templateVariables.has(name)))].sort();
      if (unknown.length) return service(`Unknown prompt template variables: [${unknown.map(name => `'${name}'`).join(", ")}]`);
    }
  }
  return null;
}
/** Core `render_user_prompt_template` for the full preview: each known placeholder is replaced by its value; anything else is left as written. */
function rendered(prompt: WirePromptState, block: WirePromptBlock): string {
  if (block.source_kind === "managed_runtime") return renderedRuntime(block.label);
  const values: Record<string, string> = { agent_name: prompt.config.agent_name, tenant_name: "Synthetic Tenant", user_id: "auth0|synthetic-user", client_timezone: "UTC", user_name: "Synthetic User", user_email: "user@example.test" };
  return block.block_type === "dynamic" ? (block.body ?? "").replace(/\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}/g, (whole, name: string) => values[name] ?? whole) : block.body ?? "";
}

type BuilderBlock = Partial<Omit<WirePromptBlock, "body" | "capabilities" | "lane" | "slot_id" | "slot_index" | "order">> & { body?: string | null; category?: string; /** `null`: no order, so Core sorts it by ID after the ordered blocks of its lane. Left out: its place in the seed. */ order?: number | null; capabilities?: Partial<WirePromptBlock["capabilities"]> };
/** What a block must be for Core to put it in a lane. */
const laneTraits: Record<Lane, Partial<WirePromptBlock>> = {
  agent_instructions: { block_type: "static", type: "static", source_kind: "literal", message: "system", mode: "cached", scope: "conversation" },
  conversation_context: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "system", mode: "cached", scope: "conversation" },
  user_turn_context: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "user", mode: "real_time", scope: "turn" },
  // Core's request model refuses a fixed-text block with a user message ("Static literal blocks must use the system message lane"), so a reminder is dynamic.
  reminders: { block_type: "dynamic", type: "dynamic", source_kind: "template", message: "user", mode: "real_time", scope: "turn" },
};
/**
 * A catalog block that Core would place in `lane`: its type and message are the ones that lane
 * means, and a reminder carries the "reminder" tag. Its slot comes from where it is seeded
 * (`seedBuilderPrompt`): blocks between two anchors share a slot and can be ordered among themselves.
 */
export function builderBlock(id: string, lane: Lane, overrides: BuilderBlock = {}): WirePromptBlock {
  const { capabilities, tags, ...rest } = overrides, base = wireBlock(id);
  const block = { ...wireBlock(id, { ownership: "tenant", order: unsetOrder, ...laneTraits[lane], ...rest, tags: [...tags ?? [], ...(lane === "reminders" ? ["reminder"] : [])] } as never), capabilities: { ...base.capabilities, ...capabilities } };
  if (laneOf(block) !== lane) throw new Error(`The overrides of ${id} put it in ${laneOf(block)}, not ${lane}.`);
  return { ...block, lane };
}
/** A block the prompt always includes, and an anchor of its lane: it cannot be removed, reordered, edited or duplicated. */
export const requiredBlock = (id: string, lane: Lane, overrides: BuilderBlock = {}) =>
  builderBlock(id, lane, { ownership: "framework", revision: null, ...overrides, capabilities: { can_edit: false, can_remove: false, can_reorder: false, can_duplicate: false, can_change_placement: false, ...overrides.capabilities } });
/** A required block the runtime fills in: it has no stored source. */
export const requiredRuntimeBlock = (id: string, lane: Lane, overrides: BuilderBlock = {}) =>
  requiredBlock(id, lane, { block_type: "dynamic", type: "dynamic", source_kind: "managed_runtime", ...overrides, body: null });

/** The prompts this fixture already holds as Core holds one (`holdAsCore`). */
const heldAsCore = new WeakSet<WirePromptState>();

export function holdAsCore(prompt: WirePromptState, options: { strict?: boolean } = {}): WirePromptState {
  if (heldAsCore.has(prompt)) return prompt;
  heldAsCore.add(prompt);
  const held = prompt.blocks;
  // The instructions block comes from P09's helper with `order: 0`; every other block without an order of its own takes its place in the seed.
  held.forEach((block, index) => { if (block.order === unsetOrder) (block as { order: number | null }).order = (index + 1) * 10; });
  seededIds.set(prompt, new Set(held.map(block => block.id)));
  Object.defineProperty(prompt, "blocks", { enumerable: true, configurable: true, get: () => placeBlocks(prompt, held) });
  Object.defineProperty(prompt.config, "effective_prompt_block_ids", {
    enumerable: true, configurable: true,
    get: () => promptSelectionError(prompt.blocks, prompt.config.prompt_block_ids) ? [...prompt.config.prompt_block_ids] : project(prompt.blocks, prompt.config.prompt_block_ids),
    set: () => { /* derived */ },
  });
  const refusal = selectionRefusal(prompt, prompt.config.prompt_block_ids);
  if (refusal && options.strict) throw new Error(`Core would not hold this selection. ${refusal.detail}`);
  const lenient = refusal !== null;
  // The block mutations first, then the selection, as Core's save does.
  (prompt as { selectionRule?: unknown }).selectionRule = (ids: string[], mutations: object[]) => mutationRefusal(prompt, mutations as Mutation[])
    ?? (lenient && selectionRefusal(prompt, prompt.config.prompt_block_ids) ? null : selectionRefusal(prompt, ids, mutations as Mutation[]));
  // Read by the block list in ./instructions.ts. Core lists its own six values for every agent.
  (prompt as { availableInputs?: unknown }).availableInputs ??= [...coreTemplateInputs];
  return prompt;
}
/**
 * Gives one agent its own saved prompt for Prompt Builder. `blocks` is the catalog in the order
 * Core's `order` would give within each lane; `blockIds` is the saved selection (removable blocks
 * only, in slot order). The prompt is held as Core holds one (`holdAsCore`, through `seedPrompt`).
 */
export function seedBuilderPrompt(state: WireState, agentId: string, input: { blocks: WirePromptBlock[]; blockIds: string[]; revision?: number; /** `available_inputs` of the block list. Default: Core's own six. */ inputs?: readonly WireTemplateInput[] }): WirePromptState {
  const unknown = input.blockIds.filter(id => !input.blocks.some(block => block.id === id)), managed = input.blockIds.filter(id => input.blocks.some(block => block.id === id && !block.capabilities.can_remove));
  if (unknown.length || managed.length) throw new Error(`seedBuilderPrompt: Core would not hold this selection. ${unknown.length ? `Unavailable: ${unknown.join(", ")}.` : `Managed: ${managed.join(", ")}.`}`);
  const prompt = seedPrompt(state, agentId, input);
  if (input.inputs) (prompt as { availableInputs?: unknown }).availableInputs = [...input.inputs];
  return prompt;
}

export const promptBuilderDomain: WireDomain = {
  name: "prompt-builder",
  handle(request) {
    const { method, body, state, target } = request;
    if (!target) return undefined;
    const prompt = state.prompts.get(target.id);
    if (!prompt) return undefined;
    const blockId = /^\/prompts\/blocks\/([^/]+)$/.exec(target.rest)?.[1];
    if (blockId && method === "GET") {
      const block = prompt.blocks.find(item => item.id === decodeURIComponent(blockId));
      return block ? request.reply(block) : request.fail(404, "Prompt block not found");
    }
    if (target.rest === "/prompts/preview" && method === "POST") {

      // against the SAVED catalog and never reads `block_mutations`: a staged block is unavailable to
      // it (400 "Invalid prompt composition"), and a staged text edit is not in the preview.
      const ids = body.prompt_block_ids;
      if (!Array.isArray(ids) || ids.some(id => typeof id !== "string") || (body.block_mutations !== undefined && !Array.isArray(body.block_mutations))) return request.fail(422, "Invalid prompt configuration");
      const refused = selectionRefusal(prompt, ids);
      if (refused) return request.fail(refused.status, refused.detail);
      const used = project(prompt.blocks, ids as string[]);
      const parts = used.map(id => { const block = prompt.blocks.find(item => item.id === id);return block?.source_kind === "managed_runtime" ? renderedRuntime(block.label) : block?.body ?? ""; }).filter(Boolean);
      const text = parts.join("\n\n");
      // AgentPromptPreview
      return request.reply({ preview: text, full_prompt: text, blocks_used: used, estimated_tokens: null, metadata: {}, dynamic_analysis: {} });
    }
    if (target.rest === "/prompts/full-preview" && method === "POST") {
      // Core `_preview_system_prompt_for_agent` with a draft: `preview_tenant_prompt_state` applies
      // `block_mutations` in memory (400 "Invalid prompt block mutation"), the selection is projected
      // against that draft catalog (400 "Invalid prompt composition"), and each effective block is
      // rendered. Nothing is saved.
      const draft = body.prompt_config as { prompt_block_ids?: unknown; block_mutations?: unknown } | null | undefined;
      if (!draft) return undefined;
      const mutations = draft.block_mutations ?? [];
      if (!Array.isArray(draft.prompt_block_ids) || draft.prompt_block_ids.some(id => typeof id !== "string") || !Array.isArray(mutations)) return request.fail(422, "Invalid prompt configuration");
      const refused = mutationRefusal(prompt, mutations as Mutation[]) ?? selectionRefusal(prompt, draft.prompt_block_ids, mutations as Mutation[]);
      if (refused) return request.fail(refused.status, refused.detail);
      const catalog = draftCatalog(prompt, mutations as Mutation[]);
      const blocks = project(catalog, draft.prompt_block_ids as string[]).map(id => catalog.find(block => block.id === id)!);
      const renderedBlocks = blocks.map(block => ({ block_id: block.id, body: rendered(prompt, block) })).filter(block => block.body);
      const system = blocks.filter(block => block.message === "system").map(block => rendered(prompt, block)).filter(Boolean).join("\n\n");
      // AgentPromptFullPreview
      return request.reply({ system_prompt: system, messages: [{ role: "system", content: system }], tokens_estimated: 0, assigned_blocks: blocks.map(block => ({ block_id: block.id, label: block.label })), rendered_blocks: renderedBlocks, invocation_mode: body.invocation_mode ?? "direct", unavailable_sections: [] });
    }
    return undefined;
  },
};
