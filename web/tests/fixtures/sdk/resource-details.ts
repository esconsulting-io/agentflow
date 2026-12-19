import {skillWire,artifactTypeWire,knowledgeBaseWire,guardrailWire} from '../sdk3-contract.ts';
// Synthetic Core wire handlers: assigned resource detail reads (skill detail and files, artifact type). Owner: P13 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// Tools, knowledge bases and guardrails have no detail endpoint here on purpose: their overlays read
// the catalog lists the resources domain already answers (GET /agent/tools/catalog, /knowledge-bases,
// /tenant/guardrails). A request for /knowledge-bases/{id} or a tool or guardrail by ID stays
// "Unimplemented synthetic endpoint", so an overlay that issues one fails its test.
import type { WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";

/** Canonical IDs for the records this module seeds. Guardrails use tenant guardrail IDs, as Core does. */
export const detailIds = {
  researchSkill: "b1000000-0000-4000-8000-000000000001", plainSkill: "b1000000-0000-4000-8000-000000000002", longSkill: "b1000000-0000-4000-8000-000000000003",
  briefArtifact: "b1000000-0000-4000-8000-000000000011", bareArtifact: "b1000000-0000-4000-8000-000000000012",
  handbookKb: "b1000000-0000-4000-8000-000000000021",
  firstTool: "90000000-0000-4000-8000-000000000010", secondTool: "90000000-0000-4000-8000-000000000011",
  piiGuardrail: "pii_detection",
} as const;

const stamp = "2026-11-02T09:30:00Z";
/** A skill as `GET /api/v1/skills` lists it (Skill). */
export function wireSkill(id: string, name: string, description: string, options: { tags?: string[]; requiredTools?: string[]; available?: boolean } = {}) {
  return skillWire({ id, name, description, tags: options.tags ?? [], required_tools: options.requiredTools ?? [], agents: [], available: options.available ?? true, default_for_new_agent: false, registered_to_agent: null, origin: "tenant", editable: true, managed: false, created_by_user_id: null, created_at: stamp, updated_at: stamp, revision: 3 });
}
interface SkillContents { body: string; files: Record<string, string> }
const skillContents = new WeakMap<WireState, Map<string, SkillContents>>();
function contents(state: WireState) {
  if (!skillContents.has(state)) skillContents.set(state, new Map());
  return skillContents.get(state)!;
}
/** Adds a skill to the catalog with the SKILL.md body and support files its detail and content reads return. */
export function seedSkill(state: WireState, skill: ReturnType<typeof wireSkill>, detail: Partial<SkillContents> = {}) {
  state.catalogs.skills.push(skill);
  contents(state).set((skill as Record<string, unknown>).id as string, { body: detail.body ?? "", files: detail.files ?? {} });
}

/** An artifact type as `GET /api/v1/artifact-types` lists it (ArtifactType). `render_spec` and `example_content` are both set or both null. */
export function wireArtifactType(id: string, name: string, label: string, description: string, options: { renderSpec?: Record<string, unknown>; exampleContent?: Record<string, unknown>; requiresReview?: boolean; displayMode?: "inline" | "panel" | "canvas"; body?: string | null; available?: boolean } = {}) {
  return artifactTypeWire({ id, name, description, body: options.body ?? null, label, inline_title: null, icon: null, default_status: null, in_progress_status: null, actions: {}, action_names: [], action_metadata: {}, state_actions: {}, event_actions: [], backend_actions: [], requires_review: options.requiresReview ?? false, review_resolves_on: [], supports_streaming: null, display_mode: options.displayMode ?? "panel", auto_open: "never", stream_progress: null, stream_result: null, summarizer_name: null,
    render_spec: options.renderSpec ?? null, example_content: options.exampleContent ?? null, available: options.available ?? true, default_for_new_agent: false, registered_to_agent: null, origin: "tenant", editable: true, managed: false, created_by_user_id: null, created_at: stamp, updated_at: stamp, agents: [] });
}
/** A knowledge base as `GET /api/v1/knowledge-bases` lists it (KnowledgeBase). */
export function wireKnowledgeBase(id: string, name: string, description: string, options: { group?: string | null; sourceType?: string | null; sourcePaths?: string[]; files?: number; documents?: number; chunks?: number; status?: string | null; chunkSize?: number | null; overlap?: number | null; strategy?: string | null; embeddingModel?: string | null; rerankerModel?: string | null; updatedAt?: string | null; available?: boolean } = {}) {
  return knowledgeBaseWire({ id, name, description, tags: [], group: options.group ?? null, icon: null, icon_color: null, icon_variant: null, animation_type: null, source_type: options.sourceType ?? null, source_paths: options.sourcePaths ?? [], chunk_size: options.chunkSize ?? null, overlap_percentage: options.overlap ?? null, chunking_strategy: options.strategy ?? null, embedding_model: options.embeddingModel ?? null, vector_db_type: null, enrichment_schema: null, contextual_model: null, contextual_mode: null, contextual_batch_size: null, context_max_chars: null, multi_vector_fields: [], default_title_alpha: null, default_field_alphas: {}, reranker_model: options.rerankerModel ?? null, reranker_top_n: null, query_processor_config: null, source_config: {},
    processing_status: options.status ?? null, processing_error: null, requires_refresh: false, refresh_required_settings: [], requires_reindex: false, searchable_index_fingerprint: null, searchable_index_version: null, file_count: options.files ?? 0, chunk_count: options.chunks ?? 0, document_count: options.documents ?? 0, is_public: false, available: options.available ?? true, capabilities: {}, enrichment_completed_at: null, tenant_id: null, created_by_user_id: null, created_at: stamp, updated_at: options.updatedAt ?? stamp, agents: [], agents_using: [], processing_stats: null });
}
/** A tenant guardrail as `GET /api/v1/tenant/guardrails` lists it (TenantGuardrailSetting). */
export function wireGuardrail(id: string, label: string, description: string, options: { stage?: "prompt" | "response"; mode?: "blocking" | "background"; evaluator?: "llm" | "deterministic"; cadence?: "every_turn" | "first_message"; policy?: string | null; replacement?: string; model?: string | null } = {}) {
  const policy = options.policy ?? null, replacement = options.replacement ?? "", model = options.model ?? null;
  return guardrailWire({ id, label, description, stage: options.stage ?? "prompt", execution_mode: options.mode ?? "blocking", evaluator_type: options.evaluator ?? "llm", policy, default_policy: policy, replacement_message: replacement, default_replacement_message: replacement, model, default_model: model, enabled: true, default_enabled: true, cadence: options.cadence ?? "every_turn", available: true, available_models: model ? [model] : [], allowed_models: [], is_custom: false, config: {}, default_config: {}, config_schema: {} });
}


const hidden = (row: { available?: unknown }, url: URL, flag = "include_unavailable") => row.available === false && url.searchParams.get(flag) !== "true";

export const resourceDetailsDomain: WireDomain = {
  name: "resource-details",
  handle(request) {
    const { path, method, state, url } = request;
    if (method !== "GET") return undefined;
    const fileRoute=/^\/api\/v1\/skills\/([^/]+)\/files\/(.+)$/.exec(path);
    if(fileRoute){const saved=contents(state).get(decodeURIComponent(fileRoute[1]!)),file=decodeURIComponent(fileRoute[2]!),content=saved?.files[file];return content===undefined?request.fail(404,'Skill file not found'):request.reply({path:file,content});}
    const skill = /^\/api\/v1\/skills\/([^/]+)(\/content)?$/.exec(path);
    if (skill) {
      const row = state.catalogs.skills.find(item => item.id === skill[1] || item.name === skill[1]);
      // As Core does: a record disabled for new assignments is only returned when the request asks for disabled records.
      if (!row) return request.fail(404, "Skill not found");
      const saved = contents(state).get(String(row.id)) ?? { body: "", files: {} };
      if (!skill[2]) return request.reply(skillWire({ ...row, body: saved.body, files: Object.entries(saved.files).map(([file, text]) => ({ path: file, size: new TextEncoder().encode(text).length })) }));
      // SkillContent: with no file_path the content is the skill's own SKILL.md body.
      const file = url.searchParams.get("file_path");
      if (file !== null && !(file in saved.files)) return request.fail(404, "Skill file not found");
      return request.reply({ id: row.id, name: row.name, file_path: file, content: file === null ? saved.body : saved.files[file] });
    }
    const artifact = /^\/api\/v1\/artifact-types\/([^/]+)$/.exec(path);
    if (artifact && artifact[1] !== "schemas" && artifact[1] !== "manifest") {
      const row = state.catalogs.artifactTypes.find(item => item.id === artifact[1] || item.name === artifact[1]);
      return row ? request.reply(artifactTypeWire(row)) : request.fail(404, "Artifact type not found");
    }
    return undefined;
  },
};
