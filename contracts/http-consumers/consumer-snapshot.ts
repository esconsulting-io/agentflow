// Generated declaration snapshot from actual first-party HTTP consumers.
import type { paths } from './consumer-wire-snapshot.js';

export namespace Sdk {
export type ApprovalResponseBody =
  paths["/api/v1/approvals/{approval_id}/respond"]["post"]["requestBody"]["content"]["application/json"];
export interface ArtifactTypeCreateOptions extends ArtifactTypeCreateRequest {}
type ArtifactTypeCreateRequest =
  paths["/api/v1/artifact-types"]["post"]["requestBody"]["content"]["application/json"];
export interface ArtifactTypeUpdateOptions extends ArtifactTypeUpdateRequest {}
type ArtifactTypeUpdateRequest =
  paths["/api/v1/artifact-types/{artifact_type_id}"]["patch"]["requestBody"]["content"]["application/json"];
export type BulkApprovalBody =
  paths["/api/v1/approvals/bulk-respond"]["post"]["requestBody"]["content"]["application/json"];
export interface ConversationRun extends ExtensibleRecord {
  id: string;
  conversation_id: string;
  root_call_id: string | null;
  message_id: string | null;
  user_id: string | null;
  status: string;
  started_at: Date | null;
  updated_at: Date | null;
  completed_at: Date | null;
  last_heartbeat_at: Date | null;
  error_info: Record<string, unknown> | null;
  metadata: Record<string, unknown> | null;
  error: string | null;
  done: boolean;
}
export interface ExtensibleRecord {
  [key: string]: unknown;
}
export type FailedTurnRetryBody =
  paths["/api/v1/conversations/{conversation_id}/turns/{message_id}/retry"]["post"]["requestBody"]["content"]["application/json"];
export interface JsonObject {
  [key: string]: JsonValue;
}
export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonObject | JsonValue[];
export interface PromptBlockUpdateOptions extends PromptBlockUpdateRequest {}
type PromptBlockUpdateRequest =
  paths["/api/v1/prompt-blocks/{prompt_block_id}"]["patch"]["requestBody"]["content"]["application/json"];
export interface RunCancellationResult extends ExtensibleRecord {
  target_kind: "run" | "conversation_message";
  success: boolean;
  run_id: string;
  conversation_id: string | null;
  message_id: string | null;
  root_call_id: string | null;
  status: string;
  message: string | null;
  fully_cancelled: boolean;
  system_event_written: boolean;
  retryable: boolean;
  error_code: string | null;
}
export interface SkillCreateOptions extends SkillCreateRequest {}
type SkillCreateRequest =
  paths["/api/v1/skills"]["post"]["requestBody"]["content"]["application/json"];
export interface SkillUpdateOptions extends SkillUpdateRequest {}
type SkillUpdateRequest =
  paths["/api/v1/skills/{skill_id}"]["patch"]["requestBody"]["content"]["application/json"];
export const TOOL_SYSTEM_VALUE_NAMES = [
  "current_user_id",
  "current_user_email",
  "current_user_display_name",
  "tenant_id",
  "agent_id",
  "conversation_id",
] as const;
export interface ToolCreateOptions extends ToolCreateRequest {}
type ToolCreateRequest =
  paths["/api/v1/tools"]["post"]["requestBody"]["content"]["application/json"];
export type ToolSystemValueName = (typeof TOOL_SYSTEM_VALUE_NAMES)[number];
export interface ToolUpdateOptions extends Omit<
  ToolUpdateRequest,
  "bound_arguments" | "locked_arguments"
> {
  /** Replaces fixed arguments; an empty object clears every lock. */
  locked_arguments?: Record<string, JsonValue>;
  /** Retain the SDK's closed system-value names; an empty object clears every binding. */
  bound_arguments?: Record<string, ToolSystemValueName>;
}
type ToolUpdateRequest =
  paths["/api/v1/tools/{tool_id}"]["patch"]["requestBody"]["content"]["application/json"];
}

export namespace Spa {
export interface AgentPromptBlocksResponse extends PromptBlockCatalog {
  prompt_block_ids: string[];
  effective_prompt_block_ids: string[];
  revision: number;
  configuration_source: PromptConfigurationSource;
  last_updated: string;
}
export interface AgentPromptBlocksUpdateRequest
  extends PromptConfigurationDraftRequest {
  expected_revision: number;
  /** Catalog snapshot used for the atomic publish optimistic lock. */
  expected_catalog_revision: string;
}
export type ApprovalCancellationReceipt =
  paths['/api/v1/approvals/{approval_id}']['delete']['responses'][200]['content']['application/json'];
export type ApprovalDecisionReceipt =
  paths['/api/v1/approvals/{approval_id}/respond']['post']['responses'][200]['content']['application/json'];
export type ApprovalResponseRequest =
  paths['/api/v1/approvals/{approval_id}/respond']['post']['requestBody']['content']['application/json'];
export type ArtifactTypeUpdatePayload =
  paths['/api/v1/artifact-types/{artifact_type_id}']['patch']['requestBody']['content']['application/json'];
export type FailedTurnRetryBody =
  paths['/api/v1/conversations/{conversation_id}/turns/{message_id}/retry']['post']['requestBody']['content']['application/json'];
export interface PromptBlock {
  id: string;
  slot_id: string;
  slot_index: number;
  label: string;
  description: string;
  category: string;
  block_type: PromptBlockType;
  source_kind: PromptBlockSourceKind;
  ownership: PromptBlockOwnership;
  lane: PromptBlockLane;
  body: string | null;
  message: PromptBlockMessage;
  mode: PromptBlockMode;
  scope: PromptBlockScope;
  tags: string[];
  order: number | null;
  ttl: number | null;
  available: boolean;
  revision: number | null;
  owner_agent_id: string | null;
  used_inputs: string[];
  /** True when a registration or shared row backs this block, so an
   * agent-level override can be reset back to that shared baseline. */
  has_shared_baseline: boolean;
  capabilities: PromptBlockCapabilities;
}
export interface PromptBlockCapabilities {
  can_edit: boolean;
  can_remove: boolean;
  can_reorder: boolean;
  can_duplicate: boolean;
  can_change_placement: boolean;
}
export interface PromptBlockCatalog {
  blocks: PromptBlock[];
  available_categories: string[];
  available_inputs: PromptTemplateInput[];
  catalog_revision: string;
}
export interface PromptBlockCreateMutation {
  action: 'create';
  block_id: string;
  block_type: PromptBlockType;
  body: string;
  description: string;
  message: PromptBlockMessage;
  mode: PromptBlockMode;
  scope: PromptBlockScope;
  tags: string[];
  order?: number | null;
  available?: boolean;
}
export type PromptBlockLane =
  | 'agent_instructions'
  | 'conversation_context'
  | 'user_turn_context'
  | 'reminders';
export type PromptBlockMessage = 'system' | 'user';
export type PromptBlockMode = 'cached' | 'real_time';
export type PromptBlockMutation =
  | PromptBlockCreateMutation
  | PromptBlockUpdateMutation
  | PromptBlockResetMutation;
export type PromptBlockOwnership = 'framework' | 'tenant' | 'agent';
export type PromptBlockPatch =
  paths['/api/v1/prompt-blocks/{prompt_block_id}']['patch']['requestBody']['content']['application/json'];
export interface PromptBlockResetMutation {
  action: 'reset';
  block_id: string;
  expected_revision: number;
}
export type PromptBlockScope = 'conversation' | 'turn';
export type PromptBlockSourceKind = 'literal' | 'template' | 'managed_runtime';
export type PromptBlockType = 'static' | 'dynamic';
export interface PromptBlockUpdateMutation {
  action: 'update';
  block_id: string;
  expected_revision: number | null;
  body: string;
  description?: string;
  message?: PromptBlockMessage;
  mode?: PromptBlockMode;
  scope?: PromptBlockScope;
  tags?: string[];
  order?: number | null;
  available?: boolean;
}
export interface PromptConfigurationDraftRequest {
  prompt_block_ids: string[];
  block_mutations: PromptBlockMutation[];
}
export type PromptConfigurationSource = 'system' | 'user';
export interface PromptTemplateInput {
  name: string;
  placeholder: string;
  description: string;
  availability: 'always' | 'contextual';
  sensitive: boolean;
}
export interface ResourceAgentRef {
  id: string;
  name: string;
}
export interface SkillCreatePayload extends SkillDraft {
  /** Agents to assign in the same transaction as the create. */
  agent_ids?: string[];
}
export interface SkillDetail extends Omit<SkillSummary, 'files'> {
  body: string;
  frontmatter: SkillFrontmatter;
  /** Files bundled alongside SKILL.md, excluding the root file itself. */
  files: SkillFile[];
}
export interface SkillDraft {
  frontmatter?: SkillFrontmatter;
  name: string;
  description: string;
  body: string;
  tags: string[];
  files: Record<string, string>;
  required_tools: string[];
}
export interface SkillFile {
  /** Path relative to the skill folder, e.g. "magazine-base.css" or "charts/donut.svg". */
  path: string;
  /** File size in bytes. */
  size: number;
}
export type SkillFrontmatter = Record<string, SkillFrontmatterValue>;
export type SkillFrontmatterValue =
  | string
  | number
  | boolean
  | null
  | SkillFrontmatterValue[]
  | { [key: string]: SkillFrontmatterValue };
export interface SkillSummary {
  id: string;
  name: string;
  description: string;
  /** `system` for bundled skills, `custom` for tenant-authored skills. */
  source: 'system' | 'custom';
  /** Tenant catalog availability; paused skills are hidden from agents at runtime. */
  available: boolean;
  /** Caller-relative: the server's sole authority for whether this principal may edit or delete the skill. */
  editable: boolean;
  default_for_new_agent: boolean;
  /** Agents this skill is assigned to. */
  agents: ResourceAgentRef[];
  /** Null only for code-defined skills without a stored row. */
  created_at: string | null;
  updated_at: string | null;
  revision: number;
  managed: boolean;
  /** Lowercase + alphanumeric + hyphens, sourced from SKILL.md frontmatter. */
  tags: string[];
  /** Runtime tool names this skill requires; ALL are required. Sorted by the backend. */
  required_tools: string[];
  /** Playbooks made available with this skill; these are not separate assignments. */
  required_skills: string[];
  required_artifacts: string[];
  /** Support files registered alongside SKILL.md; present when requested with includeFiles. */
  files?: SkillFile[];
}
export interface SkillUpdatePayload extends Partial<Omit<SkillDraft, 'name'>> {
  available?: boolean;
  delete_files?: string[];
  expected_revision?: number;
}
export type ToolCreatePayload =
  paths['/api/v1/tools']['post']['requestBody']['content']['application/json'];
export type ToolUpdatePayload =
  paths['/api/v1/tools/{tool_id}']['patch']['requestBody']['content']['application/json'];
}
