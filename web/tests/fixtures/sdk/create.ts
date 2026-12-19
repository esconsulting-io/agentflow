// Synthetic Core wire handlers: specialist creation (POST /api/v1/agent/{root}/subagents) and the
// runtime model catalog creation reads (GET /api/v1/models). Owner: P01, then P07 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
import type { WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";
import { catalogRevision, config, promptBlock, subRow } from "./state.ts";
import { createPromptRefusal } from "./instructions.ts";

const configKeys = ["description", "icon", "llm_config", "voice", "style", "verbosity", "require_approval", "tool_ids", "knowledge_base_ids", "skill_ids", "artifact_type_ids", "guardrail_ids", "parent_ids"] as const;

/** A runtime model as `GET /api/v1/models` lists it (ModelInfo). `available` and `provider_accessible` decide whether it can run. */
export function modelInfo(id: string, options: { name?: string; available?: boolean; providerAccessible?: boolean | null } = {}) {
  return { id, name: options.name ?? id, provider: "synthetic", description: null, capabilities: { context_window: 128000, supports_vision: false, supports_streaming: true, supports_tools: true, supports_reasoning: false, supports_text_verbosity: false, supports_json_schema_response_format: true, supported_sampling_parameters: [] },
    supported_reasoning_efforts: null, default_reasoning_effort: null, supported_text_verbosity: null, assigned_helpers: [], available: options.available ?? true, availability_reason: options.available === false ? "Not enabled for this workspace" : null,
    provider_accessible: options.providerAccessible ?? true, provider_access_reason: options.providerAccessible === false ? "No provider key" : null, byo_allowed: false, cost_per_1k_tokens: null, cost_per_1k_tokens_exact: null, max_tokens: null, released_at: "2026-01-01T00:00:00Z" };
}
export type WireModel = ReturnType<typeof modelInfo>;
const models = new WeakMap<WireState, WireModel[]>();
/** The runtime models a test's workspace offers. Default: one executable model, `model-ready`. */
export function creationModels(state: WireState): WireModel[] {
  if (!models.has(state)) models.set(state, [modelInfo("model-ready", { name: "Ready model" })]);
  return models.get(state)!;
}
export function setCreationModels(state: WireState, list: WireModel[]) { models.set(state, list); }

/** Catalog rows creation offers, with IDs the SDK accepts (canonical UUIDs; guardrails use tenant IDs). */
export const creationIds = {
  alphaSkill: "a1000000-0000-4000-8000-000000000001", betaSkill: "a1000000-0000-4000-8000-000000000002",
  reportArtifact: "a1000000-0000-4000-8000-000000000011", timelineArtifact: "a1000000-0000-4000-8000-000000000012",
  policiesKb: "a1000000-0000-4000-8000-000000000021", docsKb: "a1000000-0000-4000-8000-000000000022",
  findTimeTool: "a1000000-0000-4000-8000-000000000031", sendEmailTool: "a1000000-0000-4000-8000-000000000032",
  piiGuardrail: "pii-filter", safetyGuardrail: "safety-review",
} as const;
const skill = (id: string, name: string, description: string) => ({ id, name, description, available: true, default_for_new_agent: false });
const artifactType = (id: string, name: string, label: string, description: string) => ({ id, name, label, description, available: true, auto_open: "never", default_for_new_agent: false });
const knowledgeBase = (id: string, name: string, description: string) => ({ id, name, description, available: true });
export function tenantGuardrail(id: string, label: string, description: string, enabled: boolean) {
  return { id, label, description, stage: "prompt", execution_mode: "blocking", evaluator_type: "llm", policy: null, default_policy: null, replacement_message: "", default_replacement_message: "", model: null, default_model: null, enabled, default_enabled: enabled, cadence: "every_turn", available: true, available_models: [], allowed_models: [], is_custom: false, config: {}, default_config: {}, config_schema: {} };
}
/**
 * Seeds the resource catalogs a creation draft chooses from. Two of each type; the tenant has
 * one guardrail enabled by default (PII filter) and one off (Safety review).
 */
export function seedCreationCatalogs(state: WireState) {
  const ids = creationIds;
  state.catalogs.skills.push(skill(ids.alphaSkill, "Alpha skill", "Drafts weekly summaries"), skill(ids.betaSkill, "Beta skill", "Finds calendar conflicts"));
  state.catalogs.artifactTypes.push(artifactType(ids.reportArtifact, "status_report", "Status report", "A one-page status update"), artifactType(ids.timelineArtifact, "project_timeline", "Project timeline", "Milestones over time"));
  state.catalogs.knowledgeBases.push(knowledgeBase(ids.policiesKb, "Policies", "Company policies"), knowledgeBase(ids.docsKb, "Product docs", "Release notes and guides"));
  state.catalogs.tools.push({ id: ids.findTimeTool, name: "Find a time", description: "Suggests meeting slots", available: true, group: "Calendar" }, { id: ids.sendEmailTool, name: "Send email", description: "Sends a message", available: true, group: "Email" });
  state.catalogs.guardrails.push(tenantGuardrail(ids.piiGuardrail, "PII filter", "Removes personal data", true), tenantGuardrail(ids.safetyGuardrail, "Safety review", "Reviews risky replies", false));
}

export const createDomain: WireDomain = {
  name: "create",
  handle(request) {
    const { method, body, state, target, path } = request;
    if (path === "/api/v1/models" && method === "GET") return request.reply(creationModels(state));
    if (!target || target.sub || target.rest !== "/subagents" || method !== "POST") return undefined;
    // Core 0.3.0a140: [] creates an unassigned agent; omission selects the path agent.
    // A non-empty set must include the path agent. Null, duplicates, and unknown parents fail.
    const invalid = (msg: string) => request.reply({ detail: [{ type: "value_error", loc: ["body", "parent_ids"], msg: `Value error, ${msg}`, input: body.parent_ids ?? null, ctx: { error: {} } }] }, 422);
    if ("parent_ids" in body) {
      const ids = body.parent_ids;
      if (ids === null) return invalid("Assignment fields cannot be null; omit them or send a value: parent_ids");
      if (!Array.isArray(ids) || ids.some(item => typeof item !== "string")) return invalid("Input should be a valid list");
      if (new Set(ids).size !== ids.length) return request.fail(409, "Parent agent assignments cannot contain duplicate values");
      const missing = (ids as string[]).filter(item => !state.roots.some(agent => agent.id === item) && !(item in state.configs));
      if (missing.length) return request.fail(404, `Parent agents not found: ${missing.join(", ")}`);
    }
    // Prompt rules, as Core's create endpoint applies them (managed IDs, order across slots, unknown or
    // unselected blocks, body length): one call, owned by P06 (./instructions.ts `createPromptRefusal`).
    const refused = createPromptRefusal(state, body);
    if (refused) return request.fail(refused.status, refused.detail);
    const id = state.nextId(), name = String(body.name), label = typeof body.label === "string" && body.label ? body.label : null;
    const saved = { ...config(name, true), parent_ids: [target.id] } as Record<string, unknown>;
    for (const key of configKeys) if (body[key] !== undefined && body[key] !== null) saved[key] = structuredClone(body[key]);
    if (Array.isArray(body.prompt_chips)) { saved.prompt_chips = structuredClone(body.prompt_chips);saved.prompt_chips_source = "agent_override"; }
    if (body.memory_policy && typeof body.memory_policy === "object") saved.memory_policy = { ...(saved.memory_policy as object), ...body.memory_policy };
    saved.tool_count = (saved.tool_ids as string[]).length;
    // SubAgent
    const row = { ...subRow(), id, name, label, display_name: label ?? name, description: String(body.description), icon: saved.icon as null, icon_color: (body.icon_color ?? null) as null, enabled: true, tool_count: saved.tool_count as number,
      require_approval: saved.require_approval as boolean,
      voice: saved.voice as string, style: saved.style as string, verbosity: saved.verbosity as string, prompt_chips: saved.prompt_chips as never[], prompt_chips_source: saved.prompt_chips_source as string,
      tool_ids: saved.tool_ids as string[], knowledge_base_ids: saved.knowledge_base_ids as never[], skill_ids: saved.skill_ids as never[], artifact_type_ids: saved.artifact_type_ids as never[], guardrail_ids: saved.guardrail_ids as never[] };
    if (request.writesEnabled) {
      const mutations = Array.isArray(body.block_mutations) ? body.block_mutations as Record<string, unknown>[] : [];
      const blocks = mutations.filter(item => item.action === "create").map((item, index) => ({ ...promptBlock(), id: String(item.block_id), name: String(item.block_id), label: String(item.block_id), description: String(item.description ?? ""), body: String(item.body ?? ""), type: String(item.block_type), block_type: String(item.block_type), owner_agent_id: id, revision: 1, message: String(item.message), mode: String(item.mode), scope: String(item.scope), tags: (item.tags ?? []) as string[], slot_id: String(item.block_id), slot_index: index, order: index }));
      const blockIds = Array.isArray(body.prompt_block_ids) ? body.prompt_block_ids as string[] : blocks.map(block => block.id);
      state.subs.push(row as (typeof state.subs)[number]);if ((saved.parent_ids as string[]).length) state.parents.set(id, target.id);state.configs[id] = saved as never;
      state.prompts.set(id, { config: { agent_name: name, prompt_block_ids: [...blockIds], effective_prompt_block_ids: [...blockIds], scope: "tenant_default", configuration_source: "user", revision: 1, catalog_revision: catalogRevision, last_updated: row.updated_at }, blocks });
    }
    return request.reply(row, 201);
  },
};
