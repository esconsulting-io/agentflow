import { parseReasoningConfig, parseResolvedLlmConfig, parseResponseFormat, parseRetrievalMode, type ReasoningConfig, type ResolvedLlmConfig, type ResponseFormat, type RetrievalMode } from "./models.ts";
import { type KBRetrievalOptions, parseKBRetrievalOptions } from "./knowledge-bases.ts";
import { type PromptChip, type PromptChipSource, requiredPromptChips, requirePromptChipSource } from "./prompts.ts";
import { asRecord, type ExtensibleRecord, optionalBoolean, optionalNumber, optionalString } from "./types.ts";
import { assertOnlyKeys, nullableDateField, presentField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireKeys, requireNullableRecord, requireNullableStringField, requireNumberField, requireRecordArrayField, requireRecordField, requireStringArrayField } from "./fields.ts";

export const VOICES = [
  "default",
  "professional",
  "friendly",
  "candid",
  "quirky",
  "efficient",
  "nerdy",
  "cynical",
] as const;

export type Voice = (typeof VOICES)[number];

export const STYLES = [
  "default",
  "balanced",
  "bullet-pointed",
  "narrative",
  "step-by-step",
] as const;

export type Style = (typeof STYLES)[number];

export const VERBOSITIES = ["low", "medium", "high"] as const;

export type Verbosity = (typeof VERBOSITIES)[number];

export interface MemoryPolicySettings {
  archival_auto_recall: boolean;
  conversation_auto_recall: boolean;
  min_score: number;
  archival_limit: number;
  conversation_limit: number;
  conversation_max_chars: number;
  include_user_core: boolean;
  include_agent_core: boolean;
}

export type ResourceAgentRef = import("@es-agentflow/sdk").ResourceAgentRef;

export type AgentPerformanceStats = import("@es-agentflow/sdk").AgentPerformanceStats;

export const AGENT_ROLES = ["agent", "sub_agent"] as const;

export type AgentRole = (typeof AGENT_ROLES)[number];

export const AGENT_SOURCES = ["system", "custom"] as const;

export type AgentSource = (typeof AGENT_SOURCES)[number];

export interface Agent {
  id: string;
  name: string;
  description: string;
  source: AgentSource;
  available: boolean;
  editable: boolean;

  deletable?: boolean;
  default_for_new_agent: boolean;

  agents: ResourceAgentRef[];
  created_at: Date | null;
  updated_at: Date | null;
  label: string | null;
  display_name: string;
  default_display_name: string;
  display_name_override: string | null;
  created_by_user_id: string | null;
  icon: string | null;
  icon_url: string | null;
  icon_display: string | null;
  icon_color: string | null;
  role: AgentRole;
  can_be_chat_root: boolean;
  performance_stats: AgentPerformanceStats;
  tool_count: number;
  sub_agent_count: number;
  knowledge_base_count: number;
  skill_count: number;

  enable_reflection?: boolean;

  llm_config: Record<string, unknown>;
  resolved_llm_config: ResolvedLlmConfig;
  memory_policy: MemoryPolicySettings;
  retrieval_mode: RetrievalMode;
  kb_retrieval_options: KBRetrievalOptions;
  prompt_chips: PromptChip[];
  prompt_chips_source: PromptChipSource;
  default_prompt_chips: PromptChip[];

  tool_definition: Record<string, unknown> | null;
}

export interface AgentDetail extends Agent {
  keep_messages?: number;
  revision?: number;
  locked_arguments?: Record<string, unknown>;
  tenant_configurable_llm: boolean;
  additional_context: Record<string, unknown> | null;
  max_turns: number;
  voice: Voice;
  style: Style;
  verbosity: Verbosity;

  max_reflection_attempts?: number;

  reflection_model?: string | null;
  reflection_criteria?: string | null;

  require_approval: boolean;
  animation_type: string | null;
}

export type NewAgentTemplate = import("@es-agentflow/sdk").NewAgentTemplateResponse;

export interface AgentRuntimeOverrides extends ExtensibleRecord {
  retrieval_mode?: RetrievalMode | null;
  model?: string | null;
  temperature?: number | null;
  max_tokens?: number | null;
  top_p?: number | null;
  frequency_penalty?: number | null;
  presence_penalty?: number | null;
  reasoning?: ReasoningConfig | null;
  include_reasoning?: boolean | null;
  reasoning_summary?: "auto" | "concise" | "detailed" | null;
  enable_reflection?: boolean | null;
  memory_policy?: Partial<MemoryPolicySettings> | null;
  response_format?: ResponseFormat | null;
}

export const AGENT_SUMMARY_KEYS = [
  "id",
  "name",
  "description",
  "source",
  "available",
  "editable",
  "deletable",
  "default_for_new_agent",
  "agents",
  "created_at",
  "updated_at",
  "label",
  "display_name",
  "default_display_name",
  "display_name_override",
  "created_by_user_id",
  "icon",
  "icon_url",
  "icon_display",
  "icon_color",
  "role",
  "can_be_chat_root",
  "performance_stats",
  "tool_count",
  "sub_agent_count",
  "knowledge_base_count",
  "skill_count",
  "enable_reflection",
  "llm_config",
  "resolved_llm_config",
  "memory_policy",
  "retrieval_mode",
  "kb_retrieval_options",
  "prompt_chips",
  "prompt_chips_source",
  "default_prompt_chips",
  "tool_definition",
] as const;

export const AGENT_DETAIL_KEYS = [
  ...AGENT_SUMMARY_KEYS,
  "keep_messages",
  "revision",
  "tenant_configurable_llm",
  "additional_context",
  "max_turns",
  "voice",
  "style",
  "verbosity",
  "max_reflection_attempts",
  "reflection_model",
  "reflection_criteria",
  "require_approval",
  "animation_type",
  "locked_arguments",
] as const;

export function parseAgent(value: unknown): Agent {
  const raw = asRecord(value, "Agent");
  assertOnlyKeys(raw, AGENT_SUMMARY_KEYS, "Agent");
  return agentSummaryFields(raw);
}

export function parseAgentDetail(value: unknown): AgentDetail {
  const raw = asRecord(value, "AgentDetail");
  assertOnlyKeys(raw, AGENT_DETAIL_KEYS, "AgentDetail");
  requireKeys(raw, ["additional_context"], "AgentDetail");
  return {
    ...agentSummaryFields(raw),
    ...presentField(raw, "keep_messages", requireIntegerField),
    ...presentField(raw, "revision", requireIntegerField),
    ...(raw["locked_arguments"] === undefined
      ? {}
      : { locked_arguments: asRecord(raw["locked_arguments"]) }),
    tenant_configurable_llm: requireBooleanField(raw, "tenant_configurable_llm"),
    additional_context: requireNullableRecord(raw, "additional_context"),
    max_turns: requireIntegerField(raw, "max_turns"),
    voice: requireEnumField(raw, "voice", VOICES),
    style: requireEnumField(raw, "style", STYLES),
    verbosity: requireEnumField(raw, "verbosity", VERBOSITIES),
    ...presentField(raw, "max_reflection_attempts", (record, key) =>
      requireIntegerField(record, key, 0),
    ),
    ...presentField(raw, "reflection_model", requireNullableStringField),
    ...presentField(raw, "reflection_criteria", requireNullableStringField),
    require_approval: requireBooleanField(raw, "require_approval"),
    animation_type: requireNullableStringField(raw, "animation_type"),
  };
}

export function agentSummaryFields(raw: Record<string, unknown>): Agent {
  requireKeys(raw, ["created_at", "updated_at", "tool_definition"], "Agent");
  return {
    id: requireExactStringField(raw, "id"),
    name: requireExactStringField(raw, "name"),
    description: requireExactStringField(raw, "description"),
    source: requireEnumField(raw, "source", AGENT_SOURCES),
    available: requireBooleanField(raw, "available"),
    editable: requireBooleanField(raw, "editable"),
    ...presentField(raw, "deletable", requireBooleanField),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    agents: requireRecordArrayField(raw, "agents").map(parseResourceAgentRef),
    created_at: nullableDateField(raw, "created_at"),
    updated_at: nullableDateField(raw, "updated_at"),
    label: requireNullableStringField(raw, "label"),
    display_name: requireExactStringField(raw, "display_name"),
    default_display_name: requireExactStringField(raw, "default_display_name"),
    display_name_override: requireNullableStringField(raw, "display_name_override"),
    created_by_user_id: requireNullableStringField(raw, "created_by_user_id"),
    icon: requireNullableStringField(raw, "icon"),
    icon_url: requireNullableStringField(raw, "icon_url"),
    icon_display: requireNullableStringField(raw, "icon_display"),
    icon_color: requireNullableStringField(raw, "icon_color"),
    role: requireEnumField(raw, "role", AGENT_ROLES),
    can_be_chat_root: requireBooleanField(raw, "can_be_chat_root"),
    performance_stats: parseAgentPerformanceStats(raw["performance_stats"]),
    tool_count: requireIntegerField(raw, "tool_count", 0),
    sub_agent_count: requireIntegerField(raw, "sub_agent_count", 0),
    knowledge_base_count: requireIntegerField(raw, "knowledge_base_count", 0),
    skill_count: requireIntegerField(raw, "skill_count", 0),
    ...presentField(raw, "enable_reflection", requireBooleanField),
    llm_config: requireRecordField(raw, "llm_config"),
    resolved_llm_config: parseResolvedLlmConfig(raw["resolved_llm_config"]),
    memory_policy: parseMemoryPolicySettings(raw["memory_policy"]),
    retrieval_mode: parseRetrievalMode(raw["retrieval_mode"]),
    kb_retrieval_options: parseKBRetrievalOptions(raw["kb_retrieval_options"]),
    prompt_chips: requiredPromptChips(raw, "prompt_chips"),
    prompt_chips_source: requirePromptChipSource(raw, "prompt_chips_source"),
    default_prompt_chips: requiredPromptChips(raw, "default_prompt_chips"),
    tool_definition: requireNullableRecord(raw, "tool_definition"),
  };
}

export function parseResourceAgentRef(value: unknown): ResourceAgentRef {
  const raw = asRecord(value, "ResourceAgentRef");
  assertOnlyKeys(raw, ["id", "name"], "ResourceAgentRef");
  return { id: requireExactStringField(raw, "id"), name: requireExactStringField(raw, "name") };
}

export function parseAgentPerformanceStats(value: unknown): AgentPerformanceStats {
  const raw = asRecord(value, "AgentPerformanceStats");
  assertOnlyKeys(
    raw,
    [
      "name",
      "total_requests",
      "success_count",
      "error_count",
      "success_rate",
      "total_duration",
      "avg_duration",
    ],
    "AgentPerformanceStats",
  );
  return {
    name: requireExactStringField(raw, "name"),
    total_requests: requireIntegerField(raw, "total_requests", 0),
    success_count: requireIntegerField(raw, "success_count", 0),
    error_count: requireIntegerField(raw, "error_count", 0),
    success_rate: requireNumberField(raw, "success_rate"),
    total_duration: requireNumberField(raw, "total_duration"),
    avg_duration: requireNumberField(raw, "avg_duration"),
  };
}

export function parseNewAgentTemplate(value: unknown): NewAgentTemplate {
  const raw = asRecord(value, "NewAgentTemplate");
  assertOnlyKeys(
    raw,
    [
      "tool_ids",
      "skill_ids",
      "artifact_type_ids",
      "knowledge_base_ids",
      "prompt_block_ids",
      "mention_type_ids",
      "parent_ids",
      "resolved_llm_config",
    ],
    "NewAgentTemplate",
  );
  return {
    tool_ids: requireStringArrayField(raw, "tool_ids"),
    skill_ids: requireStringArrayField(raw, "skill_ids"),
    artifact_type_ids: requireStringArrayField(raw, "artifact_type_ids"),
    knowledge_base_ids: requireStringArrayField(raw, "knowledge_base_ids"),
    prompt_block_ids: requireStringArrayField(raw, "prompt_block_ids"),
    mention_type_ids: requireStringArrayField(raw, "mention_type_ids"),
    parent_ids: requireStringArrayField(raw, "parent_ids"),
    resolved_llm_config: parseResolvedLlmConfig(raw["resolved_llm_config"]),
  };
}

export function parseMemoryPolicySettings(value: unknown): MemoryPolicySettings {
  const raw: Record<string, unknown> = {
    archival_auto_recall: false, conversation_auto_recall: false, min_score: 0.25,
    archival_limit: 10, conversation_limit: 1, conversation_max_chars: 3000,
    include_user_core: true, include_agent_core: true,
    ...asRecord(value, "MemoryPolicy"),
  };
  return {
    archival_auto_recall: requireBooleanField(raw, "archival_auto_recall"),
    conversation_auto_recall: requireBooleanField(raw, "conversation_auto_recall"),
    min_score: requireNumberField(raw, "min_score"),
    archival_limit: requireIntegerField(raw, "archival_limit", 1),
    conversation_limit: requireIntegerField(raw, "conversation_limit", 1),
    conversation_max_chars: requireIntegerField(raw, "conversation_max_chars", 1),
    include_user_core: requireBooleanField(raw, "include_user_core"),
    include_agent_core: requireBooleanField(raw, "include_agent_core"),
  };
}

export function parseAgentRuntimeOverrides(value: unknown): AgentRuntimeOverrides {
  const raw = asRecord(value, "AgentRuntimeOverrides");
  return {
    ...raw,
    ...(raw["retrieval_mode"] !== undefined
      ? {
          retrieval_mode:
            raw["retrieval_mode"] === null ? null : parseRetrievalMode(raw["retrieval_mode"]),
        }
      : {}),
    model: raw["model"] === null ? null : optionalString(raw["model"]),
    temperature: raw["temperature"] === null ? null : optionalNumber(raw["temperature"]),
    max_tokens: raw["max_tokens"] === null ? null : optionalNumber(raw["max_tokens"]),
    top_p: raw["top_p"] === null ? null : optionalNumber(raw["top_p"]),
    frequency_penalty:
      raw["frequency_penalty"] === null ? null : optionalNumber(raw["frequency_penalty"]),
    presence_penalty:
      raw["presence_penalty"] === null ? null : optionalNumber(raw["presence_penalty"]),
    reasoning:
      raw["reasoning"] === null || raw["reasoning"] === undefined
        ? null
        : parseReasoningConfig(raw["reasoning"]),
    include_reasoning:
      raw["include_reasoning"] === null ? null : optionalBoolean(raw["include_reasoning"]),
    reasoning_summary:
      raw["reasoning_summary"] === null || raw["reasoning_summary"] === undefined
        ? null
        : requireEnumField(raw, "reasoning_summary", ["auto", "concise", "detailed"] as const),
    enable_reflection:
      raw["enable_reflection"] === null ? null : optionalBoolean(raw["enable_reflection"]),
    memory_policy:
      raw["memory_policy"] === null || raw["memory_policy"] === undefined
        ? null
        : parseMemoryPolicySettings(raw["memory_policy"]),
    response_format:
      raw["response_format"] === null || raw["response_format"] === undefined
        ? null
        : parseResponseFormat(raw["response_format"]),
  };
}
