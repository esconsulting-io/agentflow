import { alias, asRecord, asRecordArray, booleanDefault, dateOrNull, type ExtensibleRecord, isRecord, numberDefault, objectArray, objectDefault, optionalBoolean, optionalNumber, optionalString, requireString } from "./types.ts";
import { assertOnlyKeys, nullableDateField, nullableEnumField, nullableIntegerField, nullableStringField, requireAliasString, requireBooleanField, requireDateField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableStringField, requireRecordArrayField } from "./fields.ts";
import { artifactRefsFrom } from "./artifacts.ts";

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

export const GOAL_RUN_STATUSES = [
  "in_progress",
  "waiting",
  "blocked",
  "paused",
  "completed",
  "cancelled",
] as const;

export type GoalRunStatus = (typeof GOAL_RUN_STATUSES)[number];

export const GOAL_ATTENTION_KINDS = ["needs_approval", "needs_reply", "needs_review"] as const;

export interface ConversationDiagnostics extends ExtensibleRecord {
  conversation_id: string;
  owner_user_id: string | null;
  total_cost_usd: string;
  message_count: number;
  tool_call_count: number;
  artifact_count: number;
  duration_seconds: number;
}

export interface ConversationMessagePage extends ExtensibleRecord {
  messages: Message[];
  total: number;
  limit: number;
  offset: number;
}

export const PROMPT_BLOCK_MESSAGES = ["system", "user"] as const;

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
    creation_scope: raw["creation_scope"] === undefined ? { status: "unknown" } : parseConversationCreationScope(raw["creation_scope"]),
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

export function parseLatestRunStatus(raw: Record<string, unknown>): ConversationRunStatus | null {
  return raw["latest_run_status"] === undefined || raw["latest_run_status"] === null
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
  if (raw["version"] !== undefined && raw["version"] !== 1) throw new TypeError("Recorded creation_scope requires version 1");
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
        display_name: nullableStringField(segment, "display_name"),
      };
    }),
  };
}

export function parseConversationFeedbackSummary(value: unknown): ConversationFeedbackSummary {
  const raw: Record<string, unknown> = { positive: false, negative: false, ...asRecord(value, "ConversationFeedbackSummary") };
  return {
    ...raw,
    positive: requireBooleanField(raw, "positive"),
    negative: requireBooleanField(raw, "negative"),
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

export function parseConversationDisplayMetadata(value: unknown): ConversationDisplayMetadata {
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

export function parseConversationExtraMetadata(value: unknown): ConversationExtraMetadata {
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

export function parseConversationArtifactRef(value: unknown): ConversationArtifactRef {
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

export function parseConversationArtifactPartial(value: unknown): ConversationArtifactPartial {
  const raw = objectDefault(value);
  return {
    ...raw,
    artifact_id: optionalString(raw["artifact_id"] ?? raw["id"]),
    artifact_type: optionalString(raw["artifact_type"] ?? raw["type"]),
    content: raw["content"] ?? null,
    delta: raw["delta"] ?? null,
  };
}

export function parseConversationMessagePage(value: unknown): ConversationMessagePage {
  const raw = asRecord(value, "ConversationMessagePage");
  return {
    ...raw,
    messages: asRecordArray(raw["messages"]).map(parseMessage),
    total: numberDefault(raw["total"], 0),
    limit: numberDefault(raw["limit"], 0),
    offset: numberDefault(raw["offset"], 0),
  };
}
