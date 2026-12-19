// Agent repository domain: read-only detail for an assigned resource. Owner: P13 (see docs/workflows/scenes/README.md).
//
import {
  getSkillDetailApiV1SkillsSkillIdGet, getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet,
  getToolDetailApiV1ToolsToolIdGet, getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet,
  getGuardrailApiV1GuardrailsGuardrailIdGet,
} from "@es-agentflow/sdk";
import { sdkRecordIcon, type RecordIconFields } from '../record-icons.ts';
import { AgentFlowError } from "../responses/errors.ts";
import { parseSkillFileContent, parseSkillDetail } from "../responses/skills.ts";
import { parseArtifactTypeDetail } from "../responses/artifacts.ts";
import { parseToolDetail } from "../responses/tools.ts";
import { parseKnowledgeBaseDetail } from "../responses/knowledge-bases.ts";
import { parseGuardrailDetail } from "../responses/guardrails.ts";
import type { ArtifactTypeDetail as ArtifactType } from "../responses/artifacts.ts";
import type { KnowledgeBaseDetail as KnowledgeBase } from "../responses/knowledge-bases.ts";
import type { SkillDetail } from "../responses/skills.ts";
import type { GuardrailDetail as TenantGuardrailSetting } from "../responses/guardrails.ts";
import type { ToolDetail as Tool } from "../responses/tools.ts";
import type { SkillsDetail } from "../skills.ts";
import type { KnowledgeBaseRecord } from "../knowledge-bases.ts";
import { mapKnowledgeBaseRecord } from "../sdk-knowledge-bases-repository.ts";
import { isRecord, type GuardrailRecord } from "../guardrails.ts";
import type { ResourceSection } from "../agents.ts";
import { operations } from "./errors.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";

/** One labelled fact. A list value is shown as a list; `tone` shows the value as a status badge. */
export interface DetailFact { term: string; value: string | string[]; tone?: "success" | "warning"; presentation?: "model" }
interface DetailBase { name: string; description: string; facts: DetailFact[] }
export interface SkillDetailView extends DetailBase { kind: "skills"; record?: SkillsDetail }
export interface ArtifactDetailView extends DetailBase { kind: "artifacts"; record?: ArtifactType }
export interface ToolDetailView extends DetailBase {
  kind: "tools";
  identity?: RecordIconFields;
  source?: string;
  group?: string;
  available?: boolean;
  approval?: boolean | null;
  schema?: Record<string, unknown>;
}
/**
 * One block of facts per view of a knowledge base. `facts` is the Overview. `files.sources` are the
 * paths the record names, not a list of loaded files. No fact appears in two views.
 */
export interface KnowledgeBaseDetailView extends DetailBase { kind: "knowledge-bases"; record?: KnowledgeBaseRecord; files: { facts: DetailFact[]; sources: string[] }; content: { facts: DetailFact[] }; search: { facts: DetailFact[] } }
export interface GuardrailDetailView extends DetailBase { kind: "guardrails"; record?: GuardrailRecord }
export type ResourceDetailView = SkillDetailView | ArtifactDetailView | ToolDetailView | KnowledgeBaseDetailView | GuardrailDetailView;

export interface ResourceDetailsRepository {
  /**
   * Read-only detail of one assigned resource. Resolves null when the record is gone: a tool,
   * knowledge base or guardrail that is not in its catalog list, or a skill or artifact type Core
   * answers 404 for. SDK: `skills.retrieve`, `artifacts.retrieve_type`,
   * `tools.catalog`, `knowledge_bases.list`, `settings.list_guardrails`.
   */
  resourceDetail(section: ResourceSection, id: string, signal: AbortSignal): Promise<ResourceDetailView | null>;
  /** The text of one support file of a skill. SDK: `skills.content` with `file_path`. */
  skillFile(skillId: string, path: string, signal: AbortSignal): Promise<string>;
}
/** Every operation of ResourceDetailsRepository. Keep it complete: the compiler rejects a missing name. */
export const resourceDetailsOperations = operations<ResourceDetailsRepository>()(["resourceDetail", "skillFile"]);

/** Singular names for copy: "this skill", "Unavailable guardrail". */
export const resourceNouns: Record<ResourceSection, string> = { skills: "skill", artifacts: "artifact type", tools: "tool", "knowledge-bases": "knowledge base", guardrails: "guardrail" };

// ---- Mapping (pure; unit-tested in tests/agents-p13-resource-details.test.ts) --------------------
const availability = (available: boolean): DetailFact => available ? { term: "Availability", value: "Available", tone: "success" } : { term: "Availability", value: "Unavailable for new assignments", tone: "warning" };
/** Facts with nothing to show are left out, so a sparse record has no placeholder rows. */
const present = (facts: (DetailFact | null)[]): DetailFact[] => facts.filter((fact): fact is DetailFact => fact !== null && (Array.isArray(fact.value) ? fact.value.length > 0 : fact.value.trim() !== ""));
const text = (term: string, value: string | null | undefined): DetailFact | null => value ? { term, value } : null;
const model = (term: string, value: string | null | undefined): DetailFact | null => value?.trim() ? { term, value, presentation: "model" } : null;
/** "semantic_chunks" → "Semantic chunks". For values Core sends as identifiers. */
export function readable(value: string) {
  const words = value.replace(/[_-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "";
}
const count = (value: number) => new Intl.NumberFormat("en").format(value);

export function skillView(skill: SkillDetail): SkillDetailView {
  return { kind: "skills", record: {
      id: skill.id, name: skill.name, description: skill.description, source: skill.source === "custom" ? "User" : "System",
      tags: skill.tags, available: skill.available, body: skill.body, files: skill.files,
      revision: skill.revision, required_tools: skill.required_tools,
    }, name: skill.name, description: skill.description, facts: [] };
}

export function artifactView(type: ArtifactType): ArtifactDetailView {
  return { kind: "artifacts", record: type, name: type.label || type.name, description: type.description ?? "", facts: [] };
}

const toolSources = { system: "Built in", mcp_server: "MCP server", toolkit: "Toolkit", custom: "Custom" } as const;
export function toolView(tool: Tool): ToolDetailView {
  const source = tool.kind === "mcp_server" && tool.mcp_server_name ? `MCP server: ${tool.mcp_server_name}` : toolSources[tool.kind];
  return { kind: "tools", identity: sdkRecordIcon(tool), source, group: tool.group ?? undefined, available: tool.available !== false, approval: tool.approval_required, schema: tool.parameters, name: tool.display_name || tool.name, description: tool.description ?? "",
    facts: present([availability(tool.available !== false), text("Group", tool.group), { term: "Source", value: source }, tool.approval_required === null ? null : { term: "Approval", value: tool.approval_required ? "Required before each use" : "Not required" }]) };
}

const processing: Record<string, string> = { completed: "Ready", complete: "Ready", ready: "Ready", processing: "Processing", pending: "Waiting to process", failed: "Failed" };
function day(value: string | null) {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.valueOf()) ? new Intl.DateTimeFormat("en", { dateStyle: "medium", timeZone: "UTC" }).format(date) : null;
}
export function knowledgeBaseView(base: KnowledgeBase): KnowledgeBaseDetailView {
  const status = base.processing_status ? processing[base.processing_status.toLowerCase()] ?? readable(base.processing_status) : null;
  return { kind: "knowledge-bases", record: mapKnowledgeBaseRecord(base), name: base.name, description: base.description ?? "",
    facts: present([availability(base.available !== false), text("Status", status), text("Group", base.group), text("Source", base.source_type ? readable(base.source_type) : null), text("Updated", day(base.updated_at))]),
    files: { facts: present([{ term: "Files", value: count(base.file_count) }, { term: "Documents", value: count(base.document_count) }]), sources: [...(base.source_paths ?? [])] },
    content: { facts: present([{ term: "Chunks", value: count(base.chunk_count) }, text("Chunk size", base.chunk_size === null ? null : count(base.chunk_size)), text("Overlap", base.overlap_percentage === null ? null : `${base.overlap_percentage}%`), text("Chunking", base.chunking_strategy ? readable(base.chunking_strategy) : null)]) },
    search: { facts: present([model("Embedding model", base.embedding_model), model("Reranker", base.reranker_model)]) } };
}

export function guardrailView(guardrail: TenantGuardrailSetting): GuardrailDetailView {
  const schema = guardrail.config_schema;
  const record: GuardrailRecord = {
    ...guardrail,
    label: guardrail.name,
    enabled: guardrail.available,
    allowed_models: guardrail.available_models,
    is_custom: guardrail.source === "custom",
    config_schema: {
      ...schema,
      properties: isRecord(schema.properties) ? schema.properties : {},
      required: Array.isArray(schema.required) ? schema.required : [],
    } as GuardrailRecord["config_schema"],
  };
  return { kind: "guardrails", record, name: guardrail.name || readable(guardrail.id), description: guardrail.description, facts: [] };
}

/** What a resource that is no longer in its catalog is called. Its ID is never shown. */
export const unavailableName = (section: ResourceSection) => `Unavailable ${resourceNouns[section]}`;
/**
 * The heading and label for a resource. A record missing from its catalog is named by the resource
 * list itself (`unavailableName`, in resources.ts), never by its ID; a blank name gets the same name.
 * The ID is not consulted.
 */
export function resourceTitle(section: ResourceSection, _id: string, name: string) {
  return name.trim() || unavailableName(section);
}

export function sdkResourceDetails(context: SdkAgentsContext): ResourceDetailsRepository {
  return {
    async resourceDetail(section,id,signal) {
      const request=context.core(signal)();
      try {
        switch(section){
          case "skills":return skillView(parseSkillDetail((await getSkillDetailApiV1SkillsSkillIdGet({...request,path:{skill_id:id}})).data));
          case "artifacts":return artifactView(parseArtifactTypeDetail((await getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet({...request,path:{artifact_type_id:id}})).data));
          case "tools":return toolView(parseToolDetail((await getToolDetailApiV1ToolsToolIdGet({...request,path:{tool_id:id}})).data));
          case "knowledge-bases":return knowledgeBaseView(parseKnowledgeBaseDetail((await getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet({...request,path:{knowledge_base_id:id}})).data));
          case "guardrails":return guardrailView(parseGuardrailDetail((await getGuardrailApiV1GuardrailsGuardrailIdGet({...request,path:{guardrail_id:id}})).data));
        }
      } catch(error) {
        if(error instanceof AgentFlowError&&error.status_code===404)return null;
        throw error;
      } finally {
        signal.throwIfAborted();
      }
    },
    async skillFile(skillId,path,signal){
      const request=context.core(signal)();
      const file=path.split("/").map(encodeURIComponent).join("/");
      const {data}=await request.client.get({...request,url:`/api/v1/skills/${encodeURIComponent(skillId)}/files/${file}`});
      signal.throwIfAborted();
      return parseSkillFileContent(data).content;
    },
  };
}
