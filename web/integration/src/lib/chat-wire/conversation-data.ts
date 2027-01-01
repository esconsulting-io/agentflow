import { alias, asRecord, asRecordArray, booleanDefault, dateOrNull, isRecord, numberDefault, objectArray, objectDefault, optionalBoolean, optionalNumber, optionalString, requireString, type ExtensibleRecord } from "./wire-values.js";

export const REASONING_EFFORTS = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const;

export type ReasoningEffort = (typeof REASONING_EFFORTS)[number];

export const REASONING_MODES = ["omitted", "enabled", "disabled", "effort", "budget"] as const;

export type ReasoningMode = (typeof REASONING_MODES)[number];

export interface ReasoningConfig {
  mode?: ReasoningMode;
  effort?: ReasoningEffort | null;
  reasoning_budget_tokens?: number | null;
}

export interface Message extends ExtensibleRecord {
  id: string;
  conversation_id: string | null;
  role: string;
  content: string;
  tool_calls: Record<string, unknown>[] | null;
  timestamp: Date | null;
  part_type: string | null;
  seq: number | null;
  status: string | null;
  call_id: string | null;
  parent_call_id: string | null;
  root_call_id: string | null;
  tool_name: string | null;
  input_data: unknown;
  output_data: unknown;
  error_info: Record<string, unknown> | null;
  display_metadata: ConversationDisplayMetadata;
  extra_metadata: ConversationExtraMetadata;
  feedback: unknown;
  feedback_updated_at: Date | null;
  artifact_refs: ConversationArtifactRef[];
  guardrails: Record<string, unknown> | null;
}

export interface ConversationFeedbackSummary extends ExtensibleRecord {
  positive: boolean;
  negative: boolean;
}

export const CONVERSATION_RUN_STATUSES = [
  "queued",
  "running",
  "waiting_for_user",
  "completed",
  "failed",
  "cancelled",
] as const;

export type ConversationRunStatus = (typeof CONVERSATION_RUN_STATUSES)[number];

export interface ConversationScopeSegment {
  provider: string;
  scope_type: string;
  scope_id: string;
  display_name: string | null;
}

export type ConversationCreationScopeAttribution =
  | { status: "recorded"; version: 1; path: ConversationScopeSegment[] }
  | { status: "partition_only" | "unknown" };

export interface ConversationInfo extends ExtensibleRecord {
  id: string;
  agent_id: string | null;
  owner_user_id: string | null;
  creation_scope: ConversationCreationScopeAttribution;
  metadata: Record<string, unknown>;
  title: string | null;
  message_count: number | null;
  feedback_summary: ConversationFeedbackSummary | null;
  created_at: Date | null;
  updated_at: Date | null;
  is_active: boolean;
  origin_type: string | null;
  origin_id: string | null;
  origin_metadata: Record<string, unknown> | null;
  last_read_at: Date | null;
  last_message_at: Date | null;
  has_active_generation: boolean;
  has_active_goal: boolean;
  active_goal_id: string | null;
  active_goal_status: GoalRunStatus | null;
  active_goal_version: number | null;
  attention_status: string | null;
  access_level: string | null;
  active_goal_attention_since?: string | null;
}

export interface ConversationMetadata extends ConversationInfo {
  latest_run_status: ConversationRunStatus | null;
}

export interface ConversationCursorSummary extends ConversationInfo {
  latest_run_status: ConversationRunStatus | null;
  owner_principal: PrincipalDisplay | null;
}

export interface ConversationCreateResponse {
  conversation: ConversationMetadata;
  created: boolean;
}

export function parseConversationCreateResponse(value: unknown): ConversationCreateResponse {
  const raw = asRecord(value, "ConversationCreateResponse");
  return {
    conversation: parseConversationMetadata(raw["conversation"]),
    created: requireBooleanField(raw, "created"),
  };
}

export type ConversationListResponse = {
  conversations: ConversationCursorSummary[];
  next_cursor: string | null;
  has_more: boolean;
};

export interface ConversationTimeline extends ExtensibleRecord {
  conversation: ConversationMetadata;
  messages: Record<string, unknown>[];
  markers: ConversationMarker[];
}

export interface ConversationDisplayMetadata extends ExtensibleRecord {
  compare_group_id?: string;
  variant_index?: number;
  display_config?: Record<string, unknown>;
  show_in_timeline?: boolean;
  show_in_panel?: boolean;
  llm_format?: Record<string, unknown> | string | null;
  artifact_refs?: ConversationArtifactRef[];
  artifact_partials?: ConversationArtifactPartial[];
  resource_catalogs?: Record<string, unknown>[];
}

export interface ConversationExtraMetadata extends ExtensibleRecord {
  model?: string | null;
  model_name?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  total_tokens?: number | null;
  reasoning_tokens?: number | null;
  cached_tokens?: number | null;
  cost_usd?: number | null;
  total_cost_usd?: number | null;
  execution_status?: string | null;
  approval_id?: string | null;
  question_id?: string | null;
}

export interface ConversationArtifactRef extends ExtensibleRecord {
  artifact_id: string | null;
  artifact_type: string | null;
  part_id: string | null;
  ref: string | null;
  title: string | null;
  display_config: Record<string, unknown>;
}

export interface ConversationArtifactPartial extends ExtensibleRecord {
  artifact_id: string | null;
  artifact_type: string | null;
  content: unknown;
  delta: unknown;
}

export interface ConversationMarker extends ExtensibleRecord {
  id: string;
  conversation_id: string;
  user_id: string | null;
  kind: "needs_approval" | "needs_reply" | "needs_review";
  state: "active" | "resolved";
  source_type: "approval_request" | "question_request" | "artifact" | "goal" | null;
  source_id: string | null;
  value: Record<string, unknown>;
  created_at: Date;
  updated_at: Date;
  resolved_at: Date | null;
}

export interface ConversationMarkerListResponse extends ExtensibleRecord {
  markers: ConversationMarker[];
  total: number;
  limit: number;
  offset: number;
}

export const GOAL_RUN_STATUSES = [
  "in_progress",
  "waiting",
  "blocked",
  "paused",
  "completed",
  "cancelled",
] as const;

export type GoalRunStatus = (typeof GOAL_RUN_STATUSES)[number];

export const GOAL_CRITERION_STATUSES = [
  "pending",
  "in_progress",
  "satisfied",
  "failed",
  "skipped",
] as const;

export type GoalCriterionStatus = (typeof GOAL_CRITERION_STATUSES)[number];

export const GOAL_CONTINUATION_STATUSES = ["active", "completed", "cancelled", "failed"] as const;

export type GoalContinuationStatus = (typeof GOAL_CONTINUATION_STATUSES)[number];

export const GOAL_CONTINUATION_WAIT_KINDS = [
  "delay",
  "wait_until",
  "wait_for_any",
  "system_recheck",
] as const;

export type GoalContinuationWaitKind = (typeof GOAL_CONTINUATION_WAIT_KINDS)[number];

export const GOAL_EVENT_TYPES = [
  "created",
  "checkpointed",
  "paused",
  "resumed",
  "reopened",
  "archived",
  "criteria_updated",
  "details_updated",
  "journal_updated",
  "continuation_started",
  "continuation_closed",
  "continuation_requested",
  "continuation_ignored",
  "drift_flagged",
] as const;

export type GoalEventType = (typeof GOAL_EVENT_TYPES)[number];

export const GOAL_ACTOR_TYPES = ["user", "agent", "system", "workflow"] as const;

export type GoalActorType = (typeof GOAL_ACTOR_TYPES)[number];

export const GOAL_CHECKPOINT_OUTCOMES = [
  "continue",
  "ask_user",
  "wait",
  "block",
  "complete",
  "cancel",
] as const;

export type GoalCheckpointOutcome = (typeof GOAL_CHECKPOINT_OUTCOMES)[number];

export const GOAL_EVIDENCE_SOURCE_TYPES = [
  "conversation_part",
  "tool_result",
  "workflow_event",
  "external_system",
  "user_confirmation",
  "system_check",
] as const;

export type GoalEvidenceSourceType = (typeof GOAL_EVIDENCE_SOURCE_TYPES)[number];

export const GOAL_ATTENTION_KINDS = ["needs_approval", "needs_reply", "needs_review"] as const;

export type GoalAttentionKind = (typeof GOAL_ATTENTION_KINDS)[number];

export interface ConversationGoalEvidence extends ExtensibleRecord {
  source_type: GoalEvidenceSourceType;
  source_id: string;
  summary: string;
}

export interface ConversationGoalState extends ExtensibleRecord {
  id: string;
  conversation_id: string;
  objective: string;
  autonomy: "supervised" | "autonomous";
  status: GoalRunStatus;
  version: number;
  journal: string | null;
  created_by_user_id: string | null;
  current_summary: string | null;
  current_status_message: string | null;
  deadline_at: Date | null;
  created_at: Date;
  updated_at: Date;
  completed_at: Date | null;
  cancelled_at: Date | null;
  archived_at: Date | null;
  elapsed_seconds: number;
  seconds_until_deadline: number | null;
  is_overdue: boolean;
  is_active: boolean;
  is_paused: boolean;
  is_archived: boolean;
}

export interface ConversationGoalCriterion extends ExtensibleRecord {
  id: string;
  title: string;
  status: GoalCriterionStatus;
  ordinal: number;
  note: string | null;
  evidence: ConversationGoalEvidence[];
  created_at: Date;
  updated_at: Date;
}

export interface ConversationGoalAttention extends ExtensibleRecord {
  id: string;
  kind: GoalAttentionKind;
  updated_at: Date;
  created_at: Date;
}

export interface ConversationDiagnostics extends ExtensibleRecord {
  conversation_id: string;
  owner_user_id: string | null;
  total_cost_usd: string;
  message_count: number;
  tool_call_count: number;
  artifact_count: number;
  duration_seconds: number;
}

export interface ConversationGoalContinuation extends ExtensibleRecord {
  id: string;
  goal_id: string;
  status: GoalContinuationStatus;
  summary: string;
  wait_kind: GoalContinuationWaitKind | null;
  expected_fire_at: Date | null;
  health_check_at: Date | null;

  source?: string;
  workflow_id: string | null;
  workflow_run_id: string | null;
  created_at: Date;
  updated_at: Date;
  completed_at: Date | null;
  cancelled_at: Date | null;
  failed_at: Date | null;
}

export interface ConversationGoalEvent extends ExtensibleRecord {
  id: string;
  sequence: number;
  event_type: GoalEventType;
  actor_type: GoalActorType;
  actor_id: string | null;
  from_status: GoalRunStatus | null;
  to_status: GoalRunStatus | null;
  from_version: number | null;
  to_version: number | null;
  source_event_id: string | null;
  outcome: GoalCheckpointOutcome | null;
  summary: string | null;
  status_message: string | null;
  is_current_status: boolean;
  resolved_by_event_id: string | null;
  resolved_at: Date | null;
  evidence: ConversationGoalEvidence[];
  continuation_status: GoalContinuationStatus | null;
  continuation_reason: string | null;
  expected_fire_at: Date | null;
  created_at: Date;
}

export interface ConversationGoalOverview extends ExtensibleRecord {
  conversation_id: string;
  timeline_total: number;
  goal: ConversationGoalState | null;
  criteria: ConversationGoalCriterion[];
  attention: ConversationGoalAttention | null;
  continuations: ConversationGoalContinuation[];
  timeline: ConversationGoalEvent[];
}

export const TERMINAL_EXECUTION_STATUSES = ["completed", "failed", "cancelled"] as const;

export type TerminalExecutionStatus = (typeof TERMINAL_EXECUTION_STATUSES)[number];

const TERMINAL_EXECUTION_STATUS_SET = new Set<string>(TERMINAL_EXECUTION_STATUSES);

export function isTerminalExecutionStatus(
  status: string | null | undefined,
): status is TerminalExecutionStatus {
  return typeof status === "string" && TERMINAL_EXECUTION_STATUS_SET.has(status);
}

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

export interface ConversationRunPage extends ExtensibleRecord {
  runs: ConversationRun[];
  total: number;
  limit: number;
  offset: number;
}

export interface Artifact {
  id: string;
  conversation_id: string;
  artifact_type: string;
  content: Record<string, unknown>;

  content_hash: string;
  state: Record<string, unknown>;
  preview: Record<string, unknown> | null;
  created_by_part_id: string | null;
  updated_by_part_id: string | null;
  created_at: string | null;

  updated_at: string | null;
}

export interface ModelCapabilities extends ExtensibleRecord {
  context_window: number;
  supports_vision: boolean;
  supports_streaming: boolean;
  supports_tools: boolean;
  supports_reasoning: boolean;
  supports_text_verbosity: boolean;
  reasoning: Record<string, unknown> | null;

  supports_json_object_response_format?: boolean;
  supports_json_schema_response_format: boolean;
  supported_sampling_parameters: string[];

  supports_sampling_parameters: boolean;

  supports_top_p: boolean;
}

export type ModelPricingMode = "rate_card" | "provider_receipt" | "unavailable";

export interface ModelInfo extends ExtensibleRecord {
  id: string;
  name: string | null;
  provider: string | null;
  description: string | null;
  capabilities: ModelCapabilities;
  supported_reasoning_efforts: string[] | null;
  default_reasoning_effort: string | null;
  supported_text_verbosity: string[] | null;
  assigned_helpers: string[];
  available: boolean;
  availability_reason: string | null;
  pricing_mode: ModelPricingMode | null;
  provider_accessible: boolean | null;
  provider_access_reason: string | null;
  byo_allowed: boolean;
  cost_per_1k_tokens: Record<string, number | null> | null;
  cost_per_1k_tokens_exact: Record<string, string | null> | null;
  max_tokens: number | null;
  released_at: string;
}

export type SamplingConstraints = Record<string, Record<string, string | boolean | null>>;

export interface ModelCapabilityContract {
  capability_contract_version?: number;
  decision_question_types?: string[];
  supports_json_schema_response_format: boolean;
  supported_sampling_parameters: string[];
  sampling_constraints: SamplingConstraints;
  supported_text_verbosity?: string[] | null;
  image_generation?: ImageGenerationCapabilities | null;
}

export interface LLMModelOption extends ExtensibleRecord, ModelCapabilityContract {
  id: string;
  provider: string;
  name: string;
  category: string;
  catalog_source: string | null;
  supports_vision: boolean;
  supports_tools: boolean;
  cost_per_1k_tokens: Record<string, number | null> | null;
  cost_per_1k_tokens_exact: Record<string, string | null> | null;
  long_context_token_threshold: number | null;
  long_context_cost_per_1k_tokens: Record<string, number | null> | null;
  long_context_cost_per_1k_tokens_exact: Record<string, string | null> | null;
  context_window: number | null;
  max_tokens: number | null;
  supported_reasoning_efforts: string[] | null;
  pricing_mode: ModelPricingMode;
  available: boolean;
  availability_reason: string | null;
  provider_accessible: boolean | null;
  provider_access_reason: string | null;
  rate_card_id: string | null;
  rate_card_source: string | null;
  rate_card_source_version: string | null;
  rate_card_effective_from: string | null;
  rate_card_entries: Record<string, unknown>[] | null;
  reasoning: Record<string, unknown> | null;
}

export function parseMessage(value: unknown): Message {
  const raw = asRecord(value, "Message");
  const displayMetadata = parseConversationDisplayMetadata(
    alias(raw, ["display_metadata", "metadata"]),
  );
  const extraMetadata = parseConversationExtraMetadata(raw["extra_metadata"]);
  return {
    ...raw,
    id: requireAliasString(raw, ["id", "message_id", "part_id"], "message id"),
    conversation_id: optionalString(raw["conversation_id"]),
    role: requireString(raw, "role"),
    content: requireExactStringField(raw, "content"),
    tool_calls: Array.isArray(raw["tool_calls"]) ? objectArray(raw["tool_calls"]) : null,
    timestamp: dateOrNull(alias(raw, ["timestamp", "created_at"])),
    part_type: optionalString(raw["part_type"]),
    seq: optionalNumber(raw["seq"]),
    status: optionalString(raw["status"]),
    call_id: optionalString(raw["call_id"]),
    parent_call_id: optionalString(raw["parent_call_id"]),
    root_call_id: optionalString(raw["root_call_id"]),
    tool_name: optionalString(raw["tool_name"]),
    input_data: raw["input_data"] ?? null,
    output_data: raw["output_data"] ?? null,
    error_info:
      raw["error_info"] === undefined || raw["error_info"] === null
        ? null
        : objectDefault(raw["error_info"]),
    display_metadata: displayMetadata,
    extra_metadata: extraMetadata,
    feedback: raw["feedback"] ?? null,
    feedback_updated_at: dateOrNull(raw["feedback_updated_at"]),
    artifact_refs: artifactRefsFrom(displayMetadata, raw),
    guardrails:
      raw["guardrails"] === undefined || raw["guardrails"] === null
        ? null
        : objectDefault(raw["guardrails"]),
  };
}

export function parseConversationInfo(value: unknown): ConversationInfo {
  const raw = asRecord(value, "ConversationInfo");
  const attentionSince = raw["active_goal_attention_since"];
  if (
    attentionSince !== undefined &&
    attentionSince !== null &&
    (typeof attentionSince !== "string" || !Number.isFinite(Date.parse(attentionSince)))
  )
    throw new TypeError("active_goal_attention_since must be a timestamp or null");
  return {
    ...raw,
    id: requireString(raw, "id"),
    agent_id: optionalString(raw["agent_id"]),
    owner_user_id: optionalString(raw["owner_user_id"]),
    creation_scope: parseConversationCreationScope(raw["creation_scope"]),
    metadata: objectDefault(raw["metadata"]),
    title: optionalString(raw["title"]),
    message_count: nullableIntegerField(raw, "message_count", 0),
    feedback_summary:
      raw["feedback_summary"] === undefined || raw["feedback_summary"] === null
        ? null
        : parseConversationFeedbackSummary(raw["feedback_summary"]),
    created_at: dateOrNull(raw["created_at"]),
    updated_at: dateOrNull(raw["updated_at"]),
    is_active: booleanDefault(raw["is_active"], true),
    origin_type: optionalString(raw["origin_type"]),
    origin_id: optionalString(raw["origin_id"]),
    origin_metadata:
      raw["origin_metadata"] === undefined || raw["origin_metadata"] === null
        ? null
        : objectDefault(raw["origin_metadata"]),
    last_read_at: dateOrNull(raw["last_read_at"]),
    last_message_at: dateOrNull(raw["last_message_at"]),
    has_active_generation: booleanDefault(raw["has_active_generation"], false),
    has_active_goal: booleanDefault(raw["has_active_goal"], false),
    active_goal_id: optionalString(raw["active_goal_id"]),
    active_goal_status:
      raw["active_goal_status"] === null || raw["active_goal_status"] === undefined
        ? null
        : requireEnumField(raw, "active_goal_status", GOAL_RUN_STATUSES),
    active_goal_version: optionalNumber(raw["active_goal_version"]),
    attention_status: optionalString(raw["attention_status"]),
    access_level: optionalString(raw["access_level"]),

    ...(attentionSince !== undefined ? { active_goal_attention_since: attentionSince } : {}),
  };
}

export function parseConversationMetadata(value: unknown): ConversationMetadata {
  const raw = asRecord(value, "ConversationMetadata");
  return {
    ...parseConversationInfo(raw),
    latest_run_status: parseLatestRunStatus(raw),
  };
}

export function parseConversationCursorSummary(value: unknown): ConversationCursorSummary {
  const raw = asRecord(value, "ConversationCursorSummary");
  const info = parseConversationInfo(raw);
  if (!("owner_principal" in raw)) throw new TypeError("owner_principal is required");
  const ownerPrincipal =
    raw["owner_principal"] === null ? null : parsePrincipalDisplay(raw["owner_principal"]);
  if (ownerPrincipal !== null && ownerPrincipal.principal_id !== info.owner_user_id) {
    throw new TypeError("owner_principal must match owner_user_id");
  }
  return {
    ...info,
    latest_run_status: parseLatestRunStatus(raw),
    owner_principal: ownerPrincipal,
  };
}

function parseLatestRunStatus(raw: Record<string, unknown>): ConversationRunStatus | null {
  if (!("latest_run_status" in raw)) throw new TypeError("latest_run_status is required");
  return raw["latest_run_status"] === null
    ? null
    : requireEnumField(raw, "latest_run_status", CONVERSATION_RUN_STATUSES);
}

export function parseConversationCreationScope(
  value: unknown,
): ConversationCreationScopeAttribution {
  const raw = asRecord(value, "creation_scope");
  const status = requireEnumField(raw, "status", [
    "recorded",
    "partition_only",
    "unknown",
  ] as const);
  if (status !== "recorded") {
    assertOnlyKeys(raw, ["status"], "creation_scope");
    return { status };
  }
  assertOnlyKeys(raw, ["status", "version", "path"], "creation_scope");
  if (raw["version"] !== 1) throw new TypeError("Recorded creation_scope requires version 1");
  const path = requireRecordArrayField(raw, "path");
  if (path.length === 0) throw new TypeError("Recorded creation_scope requires a non-empty path");
  return {
    status,
    version: 1,
    path: path.map((segment): ConversationScopeSegment => {
      assertOnlyKeys(
        segment,
        ["provider", "scope_type", "scope_id", "display_name"],
        "creation_scope path segment",
      );
      return {
        provider: requireString(segment, "provider"),
        scope_type: requireString(segment, "scope_type"),
        scope_id: requireString(segment, "scope_id"),
        display_name: requireNullableStringField(segment, "display_name"),
      };
    }),
  };
}

function parseConversationFeedbackSummary(value: unknown): ConversationFeedbackSummary {
  const raw = asRecord(value, "ConversationFeedbackSummary");
  return {
    ...raw,
    positive: requireBooleanField(raw, "positive"),
    negative: requireBooleanField(raw, "negative"),
  };
}

export function parseReasoningConfig(value: unknown): ReasoningConfig {
  const raw = asRecord(value, "ReasoningConfig");
  const mode =
    raw["mode"] === undefined ? "omitted" : requireEnumField(raw, "mode", REASONING_MODES);
  const effort =
    raw["effort"] === null || raw["effort"] === undefined
      ? null
      : requireEnumField(raw, "effort", REASONING_EFFORTS);
  const reasoningBudgetTokens =
    raw["reasoning_budget_tokens"] === null || raw["reasoning_budget_tokens"] === undefined
      ? null
      : requireIntegerField(raw, "reasoning_budget_tokens", 1);
  return {
    mode,
    effort,
    reasoning_budget_tokens: reasoningBudgetTokens,
  };
}

export function parseConversationListResponse(value: unknown): ConversationListResponse {
  const raw = asRecord(value, "ConversationListResponse");
  assertOnlyKeys(raw, ["conversations", "next_cursor", "has_more"], "ConversationListResponse");
  return {
    conversations: requireRecordArrayField(raw, "conversations").map(
      parseConversationCursorSummary,
    ),
    next_cursor: requireNullableStringField(raw, "next_cursor"),
    has_more: requireBooleanField(raw, "has_more"),
  };
}

export function parseConversationTimeline(value: unknown): ConversationTimeline {
  const raw = asRecord(value, "ConversationTimeline");
  return {
    ...raw,
    conversation: parseConversationMetadata(raw["conversation"]),
    messages: asRecordArray(raw["messages"]),
    markers: asRecordArray(raw["markers"]).map(parseConversationMarker),
  };
}

export function parseConversationMarker(value: unknown): ConversationMarker {
  const raw = asRecord(value, "ConversationMarker");
  return {
    ...raw,
    id: requireString(raw, "id"),
    conversation_id: requireString(raw, "conversation_id"),
    user_id: nullableStringField(raw, "user_id"),
    kind: requireEnumField(raw, "kind", GOAL_ATTENTION_KINDS),
    state: requireEnumField(raw, "state", ["active", "resolved"] as const),
    source_type: nullableEnumField(raw, "source_type", [
      "approval_request",
      "question_request",
      "artifact",
      "goal",
    ] as const),
    source_id: nullableStringField(raw, "source_id"),
    value: asRecord(raw["value"], "ConversationMarker.value"),
    created_at: requireDateField(raw, "created_at"),
    updated_at: requireDateField(raw, "updated_at"),
    resolved_at: nullableDateField(raw, "resolved_at"),
  };
}

export function parseConversationMarkerListResponse(
  value: unknown,
): ConversationMarkerListResponse {
  const raw = asRecord(value, "ConversationMarkerListResponse");
  return {
    ...raw,
    markers: asRecordArray(raw["markers"]).map(parseConversationMarker),
    total: requireIntegerField(raw, "total", 0),
    limit: requireIntegerField(raw, "limit", 0),
    offset: requireIntegerField(raw, "offset", 0),
  };
}

export function parseConversationGoalEvidence(value: unknown): ConversationGoalEvidence {
  const raw = asRecord(value, "ConversationGoalEvidence");
  return {
    ...raw,
    source_type: requireEnumField(raw, "source_type", GOAL_EVIDENCE_SOURCE_TYPES),
    source_id: requireString(raw, "source_id"),
    summary: requireString(raw, "summary"),
  };
}

export function parseConversationGoalState(value: unknown): ConversationGoalState {
  const raw = asRecord(value, "ConversationGoalState");
  return {
    ...raw,
    id: requireString(raw, "id"),
    conversation_id: requireString(raw, "conversation_id"),
    objective: requireString(raw, "objective"),
    autonomy: requireEnumField(raw, "autonomy", ["supervised", "autonomous"] as const),
    status: requireEnumField(raw, "status", GOAL_RUN_STATUSES),
    version: requireIntegerField(raw, "version", 1),
    journal: nullableStringField(raw, "journal"),
    created_by_user_id: nullableStringField(raw, "created_by_user_id"),
    current_summary: nullableStringField(raw, "current_summary"),
    current_status_message: nullableStringField(raw, "current_status_message"),
    deadline_at: nullableDateField(raw, "deadline_at"),
    created_at: requireDateField(raw, "created_at"),
    updated_at: requireDateField(raw, "updated_at"),
    completed_at: nullableDateField(raw, "completed_at"),
    cancelled_at: nullableDateField(raw, "cancelled_at"),
    archived_at: nullableDateField(raw, "archived_at"),
    elapsed_seconds: requireIntegerField(raw, "elapsed_seconds", 0),
    seconds_until_deadline: nullableIntegerField(raw, "seconds_until_deadline"),
    is_overdue: requireBooleanField(raw, "is_overdue"),
    is_active: requireBooleanField(raw, "is_active"),
    is_paused: requireBooleanField(raw, "is_paused"),
    is_archived: requireBooleanField(raw, "is_archived"),
  };
}

export function parseConversationGoalCriterion(value: unknown): ConversationGoalCriterion {
  const raw = asRecord(value, "ConversationGoalCriterion");
  return {
    ...raw,
    id: requireString(raw, "id"),
    title: requireString(raw, "title"),
    status: requireEnumField(raw, "status", GOAL_CRITERION_STATUSES),
    ordinal: requireIntegerField(raw, "ordinal", 0),
    note: nullableStringField(raw, "note"),
    evidence: requireRecordArrayField(raw, "evidence").map(parseConversationGoalEvidence),
    created_at: requireDateField(raw, "created_at"),
    updated_at: requireDateField(raw, "updated_at"),
  };
}

export function parseConversationGoalAttention(value: unknown): ConversationGoalAttention {
  const raw = asRecord(value, "ConversationGoalAttention");
  return {
    ...raw,
    id: requireString(raw, "id"),
    kind: requireEnumField(raw, "kind", GOAL_ATTENTION_KINDS),
    updated_at: requireDateField(raw, "updated_at"),

    created_at: requireDateField(raw, "created_at"),
  };
}

export function parseConversationDiagnostics(value: unknown): ConversationDiagnostics {
  const raw = asRecord(value, "ConversationDiagnostics");
  return {
    ...raw,
    conversation_id: requireString(raw, "conversation_id"),
    owner_user_id: nullableStringField(raw, "owner_user_id"),
    total_cost_usd: requireString(raw, "total_cost_usd"),
    message_count: requireIntegerField(raw, "message_count", 0),
    tool_call_count: requireIntegerField(raw, "tool_call_count", 0),
    artifact_count: requireIntegerField(raw, "artifact_count", 0),
    duration_seconds: requireIntegerField(raw, "duration_seconds", 0),
  };
}

export function parseConversationGoalContinuation(value: unknown): ConversationGoalContinuation {
  const raw = asRecord(value, "ConversationGoalContinuation");
  if (!Object.hasOwn(raw, "workflow_id") || !Object.hasOwn(raw, "workflow_run_id")) {
    throw new TypeError(
      "ConversationGoalContinuation must include workflow_id and workflow_run_id",
    );
  }
  return {
    ...raw,
    id: requireString(raw, "id"),
    goal_id: requireString(raw, "goal_id"),
    status: requireEnumField(raw, "status", GOAL_CONTINUATION_STATUSES),
    summary: requireString(raw, "summary"),
    wait_kind: nullableEnumField(raw, "wait_kind", GOAL_CONTINUATION_WAIT_KINDS),
    expected_fire_at: nullableDateField(raw, "expected_fire_at"),
    health_check_at: nullableDateField(raw, "health_check_at"),
    workflow_id: nullableStringField(raw, "workflow_id"),
    workflow_run_id: nullableStringField(raw, "workflow_run_id"),
    created_at: requireDateField(raw, "created_at"),
    updated_at: requireDateField(raw, "updated_at"),
    completed_at: nullableDateField(raw, "completed_at"),
    cancelled_at: nullableDateField(raw, "cancelled_at"),
    failed_at: nullableDateField(raw, "failed_at"),
  };
}

export function parseConversationGoalEvent(value: unknown): ConversationGoalEvent {
  const raw = asRecord(value, "ConversationGoalEvent");
  if (!Object.hasOwn(raw, "expected_fire_at")) {
    throw new TypeError("ConversationGoalEvent must include expected_fire_at");
  }
  return {
    ...raw,
    id: requireString(raw, "id"),
    sequence: requireIntegerField(raw, "sequence", 1),
    event_type: requireEnumField(raw, "event_type", GOAL_EVENT_TYPES),
    actor_type: requireEnumField(raw, "actor_type", GOAL_ACTOR_TYPES),
    actor_id: nullableStringField(raw, "actor_id"),
    from_status: nullableEnumField(raw, "from_status", GOAL_RUN_STATUSES),
    to_status: nullableEnumField(raw, "to_status", GOAL_RUN_STATUSES),
    from_version: nullableIntegerField(raw, "from_version", 1),
    to_version: nullableIntegerField(raw, "to_version", 1),
    source_event_id: nullableStringField(raw, "source_event_id"),
    outcome: nullableEnumField(raw, "outcome", GOAL_CHECKPOINT_OUTCOMES),
    summary: nullableStringField(raw, "summary"),
    status_message: nullableStringField(raw, "status_message"),
    is_current_status: requireBooleanField(raw, "is_current_status"),
    resolved_by_event_id: nullableStringField(raw, "resolved_by_event_id"),
    resolved_at: nullableDateField(raw, "resolved_at"),
    evidence: requireRecordArrayField(raw, "evidence").map(parseConversationGoalEvidence),
    continuation_status: nullableEnumField(raw, "continuation_status", GOAL_CONTINUATION_STATUSES),
    continuation_reason: nullableStringField(raw, "continuation_reason"),
    expected_fire_at: nullableDateField(raw, "expected_fire_at"),
    created_at: requireDateField(raw, "created_at"),
  };
}

export function parseConversationGoalOverview(value: unknown): ConversationGoalOverview {
  const raw = asRecord(value, "ConversationGoalOverview");
  return {
    ...raw,
    conversation_id: requireString(raw, "conversation_id"),
    timeline_total: requireIntegerField(raw, "timeline_total", 0),
    goal:
      raw["goal"] === undefined || raw["goal"] === null
        ? null
        : parseConversationGoalState(raw["goal"]),
    criteria: requireRecordArrayField(raw, "criteria").map(parseConversationGoalCriterion),
    attention:
      raw["attention"] === undefined || raw["attention"] === null
        ? null
        : parseConversationGoalAttention(raw["attention"]),
    continuations: requireRecordArrayField(raw, "continuations").map(
      parseConversationGoalContinuation,
    ),
    timeline: requireRecordArrayField(raw, "timeline").map(parseConversationGoalEvent),
  };
}

function parseConversationDisplayMetadata(value: unknown): ConversationDisplayMetadata {
  const raw = objectDefault(value);
  const parsed: ConversationDisplayMetadata = {
    ...raw,
    artifact_refs: asRecordArray(raw["artifact_refs"] ?? raw["artifacts"]).map(
      parseConversationArtifactRef,
    ),
    artifact_partials: asRecordArray(raw["artifact_partials"]).map(
      parseConversationArtifactPartial,
    ),
    resource_catalogs: asRecordArray(raw["resource_catalogs"]),
  };
  if (isRecord(raw["display_config"])) {
    parsed.display_config = raw["display_config"];
  }
  const showInTimeline = optionalBoolean(raw["show_in_timeline"]);
  if (showInTimeline !== null) {
    parsed.show_in_timeline = showInTimeline;
  }
  const showInPanel = optionalBoolean(raw["show_in_panel"]);
  if (showInPanel !== null) {
    parsed.show_in_panel = showInPanel;
  }
  if (raw["llm_format"] !== undefined) {
    parsed.llm_format = raw["llm_format"] as string | Record<string, unknown> | null;
  }
  const compareGroupId = optionalString(raw["compare_group_id"]);
  if (compareGroupId !== null) parsed.compare_group_id = compareGroupId;
  const variantIndex = optionalNumber(raw["variant_index"]);
  if (variantIndex !== null) parsed.variant_index = variantIndex;
  return parsed;
}

function parseConversationExtraMetadata(value: unknown): ConversationExtraMetadata {
  const raw = objectDefault(value);
  return {
    ...raw,
    model: optionalString(raw["model"]),
    model_name: optionalString(raw["model_name"]),
    input_tokens: optionalNumber(raw["input_tokens"]),
    output_tokens: optionalNumber(raw["output_tokens"]),
    total_tokens: optionalNumber(raw["total_tokens"]),
    reasoning_tokens: optionalNumber(raw["reasoning_tokens"]),
    cached_tokens: optionalNumber(raw["cached_tokens"]),
    cost_usd: optionalNumber(raw["cost_usd"]),
    total_cost_usd: optionalNumber(raw["total_cost_usd"]),
    execution_status: optionalString(raw["execution_status"]),
    approval_id: optionalString(raw["approval_id"]),
    question_id: optionalString(raw["question_id"]),
  };
}

function parseConversationArtifactRef(value: unknown): ConversationArtifactRef {
  const raw = objectDefault(value);
  return {
    ...raw,
    artifact_id: optionalString(raw["artifact_id"] ?? raw["id"]),
    artifact_type: optionalString(raw["artifact_type"] ?? raw["type"]),
    part_id: optionalString(raw["part_id"]),
    ref: optionalString(raw["ref"] ?? raw["url"]),
    title: optionalString(raw["title"] ?? raw["name"]),
    display_config: objectDefault(raw["display_config"]),
  };
}

function parseConversationArtifactPartial(value: unknown): ConversationArtifactPartial {
  const raw = objectDefault(value);
  return {
    ...raw,
    artifact_id: optionalString(raw["artifact_id"] ?? raw["id"]),
    artifact_type: optionalString(raw["artifact_type"] ?? raw["type"]),
    content: raw["content"] ?? null,
    delta: raw["delta"] ?? null,
  };
}

function artifactRefsFrom(
  displayMetadata: ConversationDisplayMetadata,
  raw: Record<string, unknown>,
): ConversationArtifactRef[] {
  if (Array.isArray(displayMetadata.artifact_refs) && displayMetadata.artifact_refs.length > 0) {
    return displayMetadata.artifact_refs;
  }
  return asRecordArray(raw["artifact_refs"] ?? raw["artifacts"]).map(parseConversationArtifactRef);
}

export function parseConversationRun(value: unknown): ConversationRun {
  const raw = asRecord(value, "ConversationRun");
  const status = requireString(raw, "status");
  return {
    ...raw,
    id: requireString(raw, "id"),
    conversation_id: requireString(raw, "conversation_id"),
    root_call_id: optionalString(raw["root_call_id"]),
    message_id: optionalString(raw["message_id"]),
    user_id: optionalString(raw["user_id"]),
    status,
    started_at: dateOrNull(raw["started_at"]),
    updated_at: dateOrNull(raw["updated_at"]),
    completed_at: dateOrNull(raw["completed_at"]),
    last_heartbeat_at: dateOrNull(raw["last_heartbeat_at"]),
    error_info:
      raw["error_info"] === undefined || raw["error_info"] === null
        ? null
        : objectDefault(raw["error_info"]),
    metadata:
      raw["metadata"] === undefined || raw["metadata"] === null
        ? null
        : objectDefault(raw["metadata"]),
    error: optionalString(raw["error"]),
    done: isTerminalExecutionStatus(status),
  };
}

export function parseConversationRunPage(value: unknown): ConversationRunPage {
  const raw = asRecord(value, "ConversationRunPage");
  return {
    ...raw,
    runs: asRecordArray(raw["runs"]).map(parseConversationRun),
    total: numberDefault(raw["total"], 0),
    limit: numberDefault(raw["limit"], 0),
    offset: numberDefault(raw["offset"], 0),
  };
}

export function parseArtifact(value: unknown): Artifact {
  const raw = asRecord(value, "Artifact");
  return {
    id: requireString(raw, "id"),
    conversation_id: requireString(raw, "conversation_id"),
    artifact_type: requireString(raw, "artifact_type"),
    content: requireRecordField(raw, "content"),
    content_hash: requireString(raw, "content_hash"),
    state: requireRecordField(raw, "state"),
    preview: nullableRecordField(raw, "preview"),
    created_by_part_id: nullableStringField(raw, "created_by_part_id"),
    updated_by_part_id: nullableStringField(raw, "updated_by_part_id"),
    created_at: nullableStringField(raw, "created_at"),
    updated_at: nullableStringField(raw, "updated_at"),
  };
}

export function parseModelInfo(value: unknown): ModelInfo {
  const raw = asRecord(value, "ModelInfo");
  const capabilitiesRaw = asRecord(raw["capabilities"], "ModelInfo.capabilities");
  return {
    ...withoutKeys(raw, [
      "id",
      "name",
      "provider",
      "description",
      "capabilities",
      "supported_reasoning_efforts",
      "supportedReasoningEfforts",
      "default_reasoning_effort",
      "defaultReasoningEffort",
      "supported_text_verbosity",
      "supportedTextVerbosity",
      "assigned_helpers",
      "assignedHelpers",
      "available",
      "availability_reason",
      "availabilityReason",
      "pricing_mode",
      "pricingMode",
      "provider_accessible",
      "providerAccessible",
      "provider_access_reason",
      "providerAccessReason",
      "byo_allowed",
      "byoAllowed",
      "cost_per_1k_tokens",
      "costPer1kTokens",
      "cost_per_1k_tokens_exact",
      "costPer1kTokensExact",
      "max_tokens",
      "maxTokens",
      "released_at",
      "releasedAt",
    ]),
    id: requireString(raw, "id"),
    name: optionalNullableStringAlias(raw, ["name"], "name"),
    provider: optionalNullableStringAlias(raw, ["provider"], "provider"),
    description: optionalNullableStringAlias(raw, ["description"], "description"),
    capabilities: parseModelCapabilities(capabilitiesRaw),
    supported_reasoning_efforts: requireNullableStringArrayAlias(
      raw,
      ["supported_reasoning_efforts", "supportedReasoningEfforts"],
      "supported_reasoning_efforts",
    ),
    default_reasoning_effort: requireNullableStringAlias(
      raw,
      ["default_reasoning_effort", "defaultReasoningEffort"],
      "default_reasoning_effort",
    ),
    supported_text_verbosity: requireNullableStringArrayAlias(
      raw,
      ["supported_text_verbosity", "supportedTextVerbosity"],
      "supported_text_verbosity",
    ),
    assigned_helpers: requireStringArrayAlias(
      raw,
      ["assigned_helpers", "assignedHelpers"],
      "assigned_helpers",
    ),
    available: optionalBooleanAliasDefault(raw, ["available"], "available", true),
    availability_reason: optionalNullableStringAlias(
      raw,
      ["availability_reason", "availabilityReason"],
      "availability_reason",
    ),
    pricing_mode: nullableModelPricingMode(alias(raw, ["pricing_mode", "pricingMode"])),
    provider_accessible: optionalNullableBooleanAlias(
      raw,
      ["provider_accessible", "providerAccessible"],
      "provider_accessible",
    ),
    provider_access_reason: optionalNullableStringAlias(
      raw,
      ["provider_access_reason", "providerAccessReason"],
      "provider_access_reason",
    ),
    byo_allowed: requireBooleanAlias(raw, ["byo_allowed", "byoAllowed"], "byo_allowed"),
    cost_per_1k_tokens: requireNullableNumberValueRecordAlias(
      raw,
      ["cost_per_1k_tokens", "costPer1kTokens"],
      "cost_per_1k_tokens",
      true,
    ),
    cost_per_1k_tokens_exact: requireNullableStringValueRecordAlias(
      raw,
      ["cost_per_1k_tokens_exact", "costPer1kTokensExact"],
      "cost_per_1k_tokens_exact",
      true,
    ),
    max_tokens: requireNullableNumberAlias(raw, ["max_tokens", "maxTokens"], "max_tokens", true),
    released_at: requireAliasString(raw, ["released_at", "releasedAt"], "released_at"),
  };
}

function parseModelCapabilities(raw: Record<string, unknown>): ModelCapabilities {
  const supportedSamplingParameters = parseSupportedSamplingParameters(raw);
  return {
    ...withoutKeys(raw, [
      "context_window",
      "contextWindow",
      "supports_vision",
      "supportsVision",
      "supports_streaming",
      "supportsStreaming",
      "supports_tools",
      "supportsTools",
      "supports_reasoning",
      "supportsReasoning",
      "supports_text_verbosity",
      "supportsTextVerbosity",
      "reasoning",
      "supports_json_object_response_format",
      "supportsJsonObjectResponseFormat",
      "supports_json_schema_response_format",
      "supportsJsonSchemaResponseFormat",
      "supported_sampling_parameters",
      "supportedSamplingParameters",
      "supports_sampling_parameters",
      "supportsSamplingParameters",
      "supports_top_p",
      "supportsTopP",
    ]),
    context_window: requireNumberAlias(raw, ["context_window", "contextWindow"], "context_window"),
    supports_vision: requireBooleanAlias(
      raw,
      ["supports_vision", "supportsVision"],
      "supports_vision",
    ),
    supports_streaming: requireBooleanAlias(
      raw,
      ["supports_streaming", "supportsStreaming"],
      "supports_streaming",
    ),
    supports_tools: requireBooleanAlias(raw, ["supports_tools", "supportsTools"], "supports_tools"),
    supports_reasoning: requireBooleanAlias(
      raw,
      ["supports_reasoning", "supportsReasoning"],
      "supports_reasoning",
    ),
    supports_text_verbosity: requireBooleanAlias(
      raw,
      ["supports_text_verbosity", "supportsTextVerbosity"],
      "supports_text_verbosity",
    ),
    reasoning:
      raw["reasoning"] === undefined || raw["reasoning"] === null
        ? null
        : asRecord(raw["reasoning"], "ModelInfo.capabilities.reasoning"),
    supports_json_object_response_format:
      alias(raw, ["supports_json_object_response_format", "supportsJsonObjectResponseFormat"]) ===
      undefined
        ? false
        : requireBooleanAlias(
            raw,
            ["supports_json_object_response_format", "supportsJsonObjectResponseFormat"],
            "supports_json_object_response_format",
          ),
    supports_json_schema_response_format: requireBooleanAlias(
      raw,
      ["supports_json_schema_response_format", "supportsJsonSchemaResponseFormat"],
      "supports_json_schema_response_format",
    ),
    supported_sampling_parameters: supportedSamplingParameters,
    supports_sampling_parameters: supportedSamplingParameters.some((name) => name !== "top_p"),
    supports_top_p: supportedSamplingParameters.includes("top_p"),
  };
}

function parseSupportedSamplingParameters(raw: Record<string, unknown>): string[] {
  const current = alias(raw, ["supported_sampling_parameters", "supportedSamplingParameters"]);
  if (current !== undefined) {
    if (!Array.isArray(current) || current.some((item) => typeof item !== "string")) {
      throw new TypeError("supported_sampling_parameters must be an array of strings");
    }
    return [...(current as string[])];
  }

  const supportsSamplingParameters = requireBooleanAlias(
    raw,
    ["supports_sampling_parameters", "supportsSamplingParameters"],
    "supports_sampling_parameters",
  );
  const supported = supportsSamplingParameters
    ? ["frequency_penalty", "presence_penalty", "temperature"]
    : [];
  if (requireBooleanAlias(raw, ["supports_top_p", "supportsTopP"], "supports_top_p")) {
    supported.push("top_p");
  }
  return supported;
}

function modelPricingMode(value: unknown): LLMModelOption["pricing_mode"] {
  if (value === "rate_card" || value === "provider_receipt" || value === "unavailable") {
    return value;
  }
  throw new TypeError("pricing_mode must be rate_card, provider_receipt, or unavailable");
}

function nullableModelPricingMode(value: unknown): ModelPricingMode | null {
  if (value === undefined || value === null) return null;
  return modelPricingMode(value);
}

function requireExactStringField(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string`);
  }
  return value;
}

function requireBooleanField(record: Record<string, unknown>, key: string): boolean {
  const value = record[key];
  if (typeof value !== "boolean") {
    throw new TypeError(`${key} must be a boolean`);
  }
  return value;
}

function requireNullableStringField(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value !== null && typeof value !== "string") {
    throw new TypeError(`${key} must be a string or null`);
  }
  return value;
}

function requireEnumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  values: readonly T[],
): T {
  const value = record[key];
  if (typeof value !== "string" || !values.includes(value as T)) {
    throw new TypeError(`${key} must be one of: ${values.join(", ")}`);
  }
  return value as T;
}

function requireRecordField(record: Record<string, unknown>, key: string): Record<string, unknown> {
  return asRecord(record[key], key);
}

function requireRecordArrayField(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new TypeError(`${key} must be an array`);
  }
  return value.map((item, index) => asRecord(item, `${key}[${index}]`));
}

function assertOnlyKeys(
  record: Record<string, unknown>,
  allowed: readonly string[],
  label: string,
): void {
  const allowedKeys = new Set(allowed);
  const unknownKey = Object.keys(record).find((key) => !allowedKeys.has(key));
  if (unknownKey !== undefined) {
    throw new TypeError(`${label} contains unsupported field ${unknownKey}`);
  }
}

function nullableEnumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  allowed: readonly T[],
): T | null {
  if (record[key] === undefined || record[key] === null) {
    return null;
  }
  return requireEnumField(record, key, allowed);
}

function requireIntegerField(
  record: Record<string, unknown>,
  key: string,
  minimum?: number,
): number {
  const value = record[key];
  if (!Number.isInteger(value) || (minimum !== undefined && (value as number) < minimum)) {
    throw new TypeError(
      minimum === undefined
        ? `${key} must be an integer`
        : `${key} must be an integer greater than or equal to ${minimum}`,
    );
  }
  return value as number;
}

function nullableIntegerField(
  record: Record<string, unknown>,
  key: string,
  minimum?: number,
): number | null {
  if (record[key] === undefined || record[key] === null) {
    return null;
  }
  return requireIntegerField(record, key, minimum);
}

function nullableStringField(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string or null`);
  }
  return value;
}

function nullableRecordField(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown> | null {
  const value = record[key];
  return value === undefined || value === null ? null : asRecord(value, key);
}

function requireDateField(record: Record<string, unknown>, key: string): Date {
  const parsed = dateOrNull(record[key]);
  if (parsed === null) {
    throw new TypeError(`${key} must be a valid timestamp`);
  }
  return parsed;
}

function nullableDateField(record: Record<string, unknown>, key: string): Date | null {
  const value = record[key];
  if (value === undefined || value === null) {
    return null;
  }
  return requireDateField(record, key);
}

function requireAliasString(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string {
  const value = alias(record, names);
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} is required`);
  }
  return value;
}

function withoutKeys(
  record: Record<string, unknown>,
  keys: readonly string[],
): Record<string, unknown> {
  const result = { ...record };
  for (const key of keys) {
    delete result[key];
  }
  return result;
}

function requireBooleanAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): boolean {
  const value = alias(record, names);
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean`);
  }
  return value;
}

function optionalBooleanAliasDefault(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  defaultValue: boolean,
): boolean {
  const value = alias(record, names);
  if (value === undefined) return defaultValue;
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean or omitted`);
  }
  return value;
}

function optionalNullableBooleanAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): boolean | null {
  const value = alias(record, names);
  if (value === undefined || value === null) return null;
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean, null, or omitted`);
  }
  return value;
}

function requireNumberAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): number {
  const value = alias(record, names);
  if (!Number.isInteger(value) || (value as number) < 0) {
    throw new TypeError(`${label} must be a non-negative integer`);
  }
  return value as number;
}

function requireNullableStringAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string | null {
  const value = alias(record, names);
  if (value === null) return null;
  if (typeof value !== "string") {
    throw new TypeError(`${label} must be a string or null`);
  }
  return value;
}

function optionalNullableStringAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string | null {
  const value = alias(record, names);
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") {
    throw new TypeError(`${label} must be a string, null, or omitted`);
  }
  return value;
}

function requireNullableStringArrayAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string[] | null {
  const value = alias(record, names);
  if (value === null) return null;
  if (!Array.isArray(value)) {
    throw new TypeError(`${label} must be an array of strings or null`);
  }
  const result: string[] = [];
  for (const item of value as unknown[]) {
    if (typeof item !== "string") {
      throw new TypeError(`${label} must be an array of strings or null`);
    }
    result.push(item);
  }
  return result;
}

function requireStringArrayAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string[] {
  const value = alias(record, names);
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string")) {
    throw new TypeError(`${label} must be an array of strings`);
  }
  return [...(value as string[])];
}

function requireNullableNumberAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): number | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (!Number.isInteger(value) || (value as number) < 0) {
    throw new TypeError(`${label} must be a non-negative integer or null`);
  }
  return value as number;
}

function requireNullableNumberValueRecordAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): Record<string, number | null> | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (
    !isRecord(value) ||
    Object.values(value).some(
      (item) => item !== null && (typeof item !== "number" || !Number.isFinite(item)),
    )
  ) {
    throw new TypeError(`${label} must be a finite-number-or-null record or null`);
  }
  return value as Record<string, number | null>;
}

function requireNullableStringValueRecordAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): Record<string, string | null> | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (
    !isRecord(value) ||
    Object.values(value).some((item) => item !== null && typeof item !== "string")
  ) {
    throw new TypeError(`${label} must be a string-or-null record or null`);
  }
  return value as Record<string, string | null>;
}

export interface PrincipalDisplay {
  principal_id: string;
  kind: "human" | "service" | "system" | "unknown";
  display_name: string | null;
  source: "verified_auth" | "historical_snapshot" | null;
  observed_at: string | null;
  profile_status: "known" | "unknown" | "deleted";
}

export function parsePrincipalDisplay(value: unknown): PrincipalDisplay {
  const raw = asRecord(value, "PrincipalDisplay");
  assertOnlyKeys(
    raw,
    ["principal_id", "kind", "display_name", "source", "observed_at", "profile_status"],
    "PrincipalDisplay",
  );
  return {
    principal_id: requireString(raw, "principal_id"),
    kind: requireEnumField(raw, "kind", ["human", "service", "system", "unknown"] as const),
    display_name: requireNullableStringField(raw, "display_name"),
    source:
      raw["source"] === null
        ? null
        : requireEnumField(raw, "source", ["verified_auth", "historical_snapshot"] as const),
    observed_at: requireNullableStringField(raw, "observed_at"),
    profile_status: requireEnumField(raw, "profile_status", [
      "known",
      "unknown",
      "deleted",
    ] as const),
  };
}

export interface ImageGenerationCapabilities {
  aspect_ratios: string[];
  backgrounds: string[];
  default_quality: string | null;
  default_size: string;
  image_output_cost_per_1k_tokens: string;
  output_formats: string[];
  pricing_source: string;
  qualities: string[];
  sizes: string[];
}
