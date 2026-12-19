import type { AgentLlmConfig } from "../../../src/lib/responses/models.ts";
import type { ScopeOption, ScopePath, ScopeProvider } from "../../../src/lib/responses/resources/admin_scopes.ts";

export const rootId = "90000000-0000-4000-8000-000000000001";
export const specialistId = "90000000-0000-4000-8000-000000000002";
export const productId = "90000000-0000-4000-8000-000000000003";
export const otherProductId = "90000000-0000-4000-8000-000000000004";
export const ref = { provider: "standalone", scope_type: "product", scope_id: productId };
const option = { id: productId, label: "Connected product", value: productId, level_id: "product", display_name: "Connected product", description: null, parent_level_id: null, parent_value: null, disabled: false, metadata: {}, ref, parent_ref: null };
export const authorizedPath: ScopePath = { provider_id: "standalone", scope: ref, path: [ref], segments: [option], resolved: true };
export const catalogRevision = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

const memory = { archival_auto_recall: true, conversation_auto_recall: false, min_score: 0.4, archival_limit: 8, conversation_limit: 3, conversation_max_chars: 1500, include_user_core: true, include_agent_core: false };
/** Saved configuration as `GET …/config` returns it (AgentConfig, or SubAgentConfig when `sub`). */
export function config(name: string, sub = false) {
  const llmConfig: AgentLlmConfig = { model: "saved-provider-model", temperature: 0.35, reasoning: { mode: "effort", effort: "high" } };
  return { name, description: "Authoritative saved description", icon: null, llm_config: llmConfig, max_turns: 10, voice: "friendly", style: "balanced", verbosity: "high", prompt_chips: [], prompt_chips_source: "default", default_prompt_chips: [], memory_policy: { ...memory }, tool_ids: ["90000000-0000-4000-8000-000000000011"], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], tool_count: 1, sub_agent_count: 0,
    ...(sub ? { require_approval: false, parent_ids: [rootId] } : { icon_color: null, additional_context: null, mention_type_keys: null }) };
}
/** A specialist row as `GET /agent/{root}/subagents` returns it (SubAgent). */
export function subRow() {
  return { id: specialistId, name: "specialist-internal", label: "SDK Specialist", display_name: "SDK Specialist", description: "Specialist description", icon: null, icon_type: null, icon_url: null, icon_display: null, icon_color: null, is_system_agent: false, created_by_user_id: null, inherits_parent_tools: false, tool_count: 1, enabled: false, require_approval: false, voice: "friendly", style: "balanced", verbosity: "high", prompt_chips: [], prompt_chips_source: "default", tool_ids: ["90000000-0000-4000-8000-000000000011"], knowledge_base_ids: [], skill_ids: [], artifact_type_ids: [], guardrail_ids: [], created_at: "2026-11-08T00:00:00Z", updated_at: "2026-11-08T00:00:00Z" };
}
/** A prompt block as `GET …/prompts/blocks` lists it (PromptBlockCatalogItem). */
export function promptBlock() {
  return { id: "instructions", name: "instructions", label: "Instructions", description: "Saved instructions", body: "Authoritative saved instructions.", type: "static", block_type: "static", source_kind: "literal", ownership: "agent", lane: "agent_instructions", owner_agent_id: specialistId as string | null, revision: 4 as number | null, message: "system", mode: "cached", scope: "conversation", tags: [] as string[], order: 0, enabled: true, capabilities: { can_edit: true, can_remove: true, can_reorder: true, can_duplicate: true, can_change_placement: true }, slot_id: "instructions", slot_index: 0, used_inputs: [], has_shared_baseline: false };
}
export type WireConfig = ReturnType<typeof config> & Record<string, unknown>;
export type WireSubAgent = ReturnType<typeof subRow>;
export type WirePromptBlock = ReturnType<typeof promptBlock>;
export interface WirePromptState {
  /** AgentPromptConfig */
  config: { agent_name: string; prompt_block_ids: string[]; effective_prompt_block_ids: string[]; scope: string; configuration_source: string; revision: number; catalog_revision: string; last_updated: string };
  blocks: WirePromptBlock[];
}
export interface WireCatalogItem { id: string; name: string; description: string; available: boolean; [key: string]: unknown }

export function createWireState() {
  const roots = [{ id: rootId, name: "MainAgent", display_name: "SDK Coordinator", description: "Coordinator description", metadata: {}, is_system: false }];
  const sub = subRow();
  const subs = [sub];
  const configs: Record<string, WireConfig> = { [rootId]: config("MainAgent"), [specialistId]: config("specialist-internal", true) };
  const promptConfig = { agent_name: "coordinator", prompt_block_ids: ["instructions"], effective_prompt_block_ids: ["instructions"], scope: "tenant_default", configuration_source: "user", revision: 7, catalog_revision: catalogRevision, last_updated: "2026-11-08T00:00:00Z" };
  const block = promptBlock();
  // The two seeded agents share one prompt state, as the original fixture did. Created agents get their own.
  const seededPrompt: WirePromptState = { config: promptConfig, blocks: [block] };
  const prompts = new Map<string, WirePromptState>([[rootId, seededPrompt], [specialistId, seededPrompt]]);
  const effective = { provider_id: "standalone", path: [ref], config: {}, sources: [], resource_bindings: [] as Record<string, unknown>[], resource_decisions: [], tool_decisions: [] };
  /** Effective configuration per scope provider; a provider that is not listed answers `effective`. */
  const effectiveByProvider = new Map<string, typeof effective>([["standalone", effective]]);
  const scopeProviders: ScopeProvider[] = [{ id: "standalone", provider_id: "standalone", label: "Standalone", display_name: "Standalone", description: null, levels: [{ id: "product", label: "Product", description: null, parent_level_id: null, required: true, placeholder: null, search_placeholder: null, empty_label: null, metadata: {} }], metadata: {} }];
  const scopeOptions: ScopeOption[] = [structuredClone(option)];
  const scopePaths = new Map<string, ScopePath>([[productId, structuredClone(authorizedPath)]]);
  const catalogs = {
    tools: [{ id: "90000000-0000-4000-8000-000000000010", name: "Same tool name", description: "First identity", available: true }, { id: "90000000-0000-4000-8000-000000000011", name: "Same tool name", description: "Second identity", available: true }] as WireCatalogItem[],
    skills: [] as Record<string, unknown>[], artifactTypes: [] as Record<string, unknown>[], knowledgeBases: [] as Record<string, unknown>[], guardrails: [] as Record<string, unknown>[],
  };
  let created = 0;
  return {
    roots, sub, subs, configs, promptConfig, block, prompts, effective, effectiveByProvider, scopeProviders, scopeOptions, scopePaths, catalogs,
    /** Owning root agent for each specialist ID. */
    parents: new Map<string, string>([[specialistId, rootId]]),
    /** Deterministic identity for a record a synthetic create returns. */
    nextId() { return `90000000-0000-4000-8000-0000000001${String(++created).padStart(2, "0")}`; },
  };
}
export type WireState = ReturnType<typeof createWireState>;
