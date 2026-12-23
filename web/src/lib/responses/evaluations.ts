import { asRecord, booleanDefault, dateOrNull, type ExtensibleRecord, numberDefault, objectArray, objectDefault, optionalNumber, optionalString, requireString } from "./types.ts";
import { type AgentRuntimeOverrides, parseAgentRuntimeOverrides } from "./agents.ts";
import { parseReasoningConfig, type ReasoningConfig } from "./models.ts";
import { type ConversationMarker, type ConversationMetadata, parseConversationMarker, parseConversationMetadata } from "./conversations.ts";
import { assertOnlyKeys, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableStringField, requireRecordArrayField, requireStringArrayField } from "./fields.ts";

export type AgentLabCandidateKind = "agent" | "sub_agent";

export interface AgentLabCandidate extends ExtensibleRecord {
  id: string;
  kind: AgentLabCandidateKind;
  agent_id: string;
  parent_agent_id: string | null;
  name: string;
  display_name: string;
  description: string;
  icon: string | null;
  icon_display: string | null;
  icon_color: string | null;
  runtime_defaults: AgentRuntimeOverrides | null;
  runtime_overrides: AgentRuntimeOverrides | null;
  tool_count: number;
  is_available: boolean;
}

export interface AgentLabSessionCandidate extends AgentLabCandidate {
  conversation_id: string;
}

export interface AgentLabCandidateListResponse extends ExtensibleRecord {
  candidates: AgentLabCandidate[];
}

export type EvaluationSavedQuestionTurn = import("@es-agentflow/sdk").EvaluationSavedQuestionTurn;

export type EvaluationQuestionTurn = import("@es-agentflow/sdk").EvaluationQuestionTurn;

export interface EvaluationToolMock {
  tool_id: string;
  tool_name: string;
  contract_hash: string;
  response: unknown;
}

const EVALUATION_RUN_STATUSES = ["queued", "running", "completed", "failed", "cancelled"] as const;
export type EvaluationRunStatus = (typeof EVALUATION_RUN_STATUSES)[number];

export type EvaluationAttemptStatus =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "unknown"
  | "not_run";

export interface EvaluationJudgeVerdict extends ExtensibleRecord {
  verdict: "pass" | "fail";
  reason: string;
}

export type EvaluationJudgeTurnVerdict = import("@es-agentflow/sdk").EvaluationJudgeTurnVerdict;

export interface EvaluationJudgeAttempt extends ExtensibleRecord {
  id: string;
  candidate_attempt_id: string;
  judge_agent_id: string;

  model_id: string;

  reasoning: ReasoningConfig;
  attempt_number: number;
  conversation_id: string | null;
  status: EvaluationAttemptStatus;
  verdict: EvaluationJudgeVerdict | null;

  turn_verdicts: EvaluationJudgeTurnVerdict[] | null;
  error: string | null;
  error_category: string | null;
  metrics: EvaluationAttemptMetrics;
}

export interface EvaluationLabRunLink {
  run_id: string;
  attempt_id: string;
  session_id: string;
  candidate_ids: string[];
  scope: "attempt" | "question_set";
  source_config_fingerprint?: string | null;
  validation_question_set_ids?: string[] | null;
}

export type EvaluationLabRunReference = import("@es-agentflow/sdk").EvaluationLabRunReference;

export interface EvaluationLabSource {
  tool_mocks?: EvaluationToolMock[];
  run_id: string;
  attempt_id: string;
  question_id: string;
  turns: EvaluationQuestionTurn[];
  eval_environment: string | null;
  judge_model_id: string;
  judge_reasoning: ReasoningConfig;
  judge_max_tokens: number;
  runtime_overrides: AgentRuntimeOverrides;
  verdict: EvaluationJudgeVerdict | null;
  baseline_configuration_verified?: boolean;
  request_overrides?: Record<string, unknown>;
  source_config_fingerprint?: string | null;
}

export interface EvaluationCandidateAttempt extends ExtensibleRecord {
  label?: string | null;
  id: string;
  question_id: string;
  agent_id: string;
  model_id: string | null;
  reasoning: ReasoningConfig;
  candidate_position: number;
  attempt_number: number;
  conversation_id: string | null;

  candidate_answer: string | null;
  status: EvaluationAttemptStatus;
  error: string | null;
  error_category: string | null;

  failed_turn: number | null;
  metrics: EvaluationAttemptMetrics;
  judge_attempts: EvaluationJudgeAttempt[];
}

export interface EvaluationQuestion extends ExtensibleRecord {
  tool_mocks?: EvaluationToolMock[];
  id: string;
  position: number;
  scenario_id: string | null;
  turns: EvaluationSavedQuestionTurn[];
  eval_environment: string | null;
  candidate_attempts: EvaluationCandidateAttempt[];
}

export type EvaluationJudge = import("@es-agentflow/sdk").EvaluationJudgeResponse;

export type EvaluationBulkKind = "rerun_failed" | "rejudge";

export type EvaluationBulkActivity = import("@es-agentflow/sdk").EvaluationBulkActivityResponse;

export interface EvaluationRun extends ExtensibleRecord {
  source_evaluation?: EvaluationLabRunLink | null;
  id: string;

  name?: string | null;

  owner_user_id: string;
  status: EvaluationRunStatus;
  created_at: Date;
  updated_at: Date;
  question_set_ids: string[];

  max_cost_usd: string | null;
  judge: EvaluationJudge;

  activity: EvaluationBulkActivity | null;
  questions: EvaluationQuestion[];
  agent_configuration?: EvaluationConfigurationSummary | null;
}

export type EvaluationReportMetricStatus = "available" | "partial" | "incomplete" | "unavailable";

export type EvaluationReportMetricProvenance =
  | "judge_verdicts"
  | "execution_metrics"
  | "usage_ledger";

export type EvaluationReportMetricUnit =
  | "ratio"
  | "usd_total"
  | "usd_per_candidate_execution"
  | "seconds_total"
  | "seconds_per_completed_attempt"
  | "tokens_per_candidate_execution";

export type EvaluationReportMetric = import("@es-agentflow/sdk").EvaluationReportMetricResponse;

export type EvaluationAttemptTokens = import("@es-agentflow/sdk").EvaluationAttemptTokensResponse;

export interface EvaluationAttemptMetrics extends ExtensibleRecord {

  cost: EvaluationReportMetric;

  held_usd: string | null;

  execution_time: EvaluationReportMetric;

  approval_wait: EvaluationReportMetric;
  waiting_for_user: boolean;
  tokens: EvaluationAttemptTokens;

  llm_calls: number;

  tool_calls: number;
  started_at: Date | null;

  completed_at: Date | null;
}

export interface AgentLabSeedAudit extends ExtensibleRecord {
  source_conversation_id: string;
  source_assistant_part_id: string;
  source_user_part_id: string;
  source_agent_id: string;
  source_runtime_defaults: AgentRuntimeOverrides | null;
}

export interface AgentLabAttachment {
  file_id: string;
  original_name: string;
  file_type: string;
  file_size: number;
  content_type: string | null;
}

export interface AgentLabSeed extends AgentLabSeedAudit {
  prompt: string;
  response: string;
  attachments?: AgentLabAttachment[];
}

export type AgentLabChangePath =
  | "model"
  | "reasoning"
  | "reasoning_effort"
  | "temperature"
  | "top_p"
  | "frequency_penalty"
  | "presence_penalty"
  | "max_tokens"
  | "response_format"
  | "enable_reflection"
  | "selected_tools"
  | "skills"
  | "artifacts"
  | "prompt_blocks"
  | "prompt_block_removals";

export const AGENT_LAB_CHANGE_PATHS = [
  "model",
  "reasoning",
  "reasoning_effort",
  "temperature",
  "top_p",
  "frequency_penalty",
  "presence_penalty",
  "max_tokens",
  "response_format",
  "enable_reflection",
  "selected_tools",
  "skills",
  "artifacts",
  "prompt_blocks",
  "prompt_block_removals",
] as const;

export type AgentLabConfigChangeOperation = "add" | "remove" | "replace" | "set";

export const AGENT_LAB_CONFIG_CHANGE_OPERATIONS = ["add", "remove", "replace", "set"] as const;

export interface AgentLabEffectiveConfig extends ExtensibleRecord {
  runtime_overrides: Record<string, unknown>;
  selected_tools: string[] | null;
  skills: string[] | null;
  artifacts: string[] | null;
  prompt_blocks: Record<string, unknown>[] | null;
  prompt_block_removals: string[] | null;
}

export interface AgentLabConfigChangeFields extends ExtensibleRecord {
  operation: AgentLabConfigChangeOperation;
  rationale: string;
}

export interface AgentLabReasoningConfigChange extends AgentLabConfigChangeFields {
  path: "reasoning";
  value: ReasoningConfig;
}

export interface AgentLabSettingConfigChange extends AgentLabConfigChangeFields {
  path: Exclude<AgentLabChangePath, "reasoning">;
  value: unknown;
}

export type AgentLabConfigChange = AgentLabReasoningConfigChange | AgentLabSettingConfigChange;

export interface AgentLabProposal extends ExtensibleRecord {
  id: string;
  title: string;
  hypothesis: string;
  changes: AgentLabConfigChange[];
  effective_config: AgentLabEffectiveConfig;
  expected_tradeoffs: string;
}

export interface AgentLabFeedback extends ExtensibleRecord {
  text: string | null;
}

export type AgentLabRecommendationAttemptStatus =
  | "idle"
  | "queued"
  | "processing"
  | "completed"
  | "failed";

export const AGENT_LAB_RECOMMENDATION_ATTEMPT_STATUSES = [
  "idle",
  "queued",
  "processing",
  "completed",
  "failed",
] as const;

export interface AgentLabRecommendationAttempt extends ExtensibleRecord {
  id: string;
  job_id: string | null;
  status: AgentLabRecommendationAttemptStatus;
  error: string | null;
  retry_of_attempt_id: string | null;
}

export type AgentLabProposalStatus = "recommended" | "edited" | "approved" | "rejected";

export const AGENT_LAB_PROPOSAL_STATUSES = ["recommended", "edited", "approved", "rejected"] as const;

export interface AgentLabStoredProposal extends ExtensibleRecord {
  proposal: AgentLabProposal;
  status: AgentLabProposalStatus;
  revision: number;
  approved_candidate_id: string | null;
}

export interface AgentLabAutoState extends ExtensibleRecord {
  mode: "manual" | "auto";
  feedback: AgentLabFeedback | null;
  attempt: AgentLabRecommendationAttempt | null;
  proposals: AgentLabStoredProposal[];
}

export interface AgentLabPromotedAgent extends ExtensibleRecord {
  agent_id: string;
  name: string;
  description: string;
}

export interface AgentLabCreatedAgent extends AgentLabPromotedAgent {
  candidate_id: string;
}

export interface AgentLabStoredMessageResponse extends ExtensibleRecord {
  candidate_id: string;
  message_id: string;
  content: string;
  observed: boolean;
  recommended: boolean;
  recommended_reason: string | null;
  runtime_overrides: AgentRuntimeOverrides | null;
  effective_config: AgentLabEffectiveConfig | null;
}

export interface AgentLabMessageResponse extends AgentLabStoredMessageResponse {
  status: AgentLabMessageResponseStatus | null;
  error_info: Record<string, unknown> | null;
}

export interface AgentLabMessage extends ExtensibleRecord {
  id: string;
  prompt: string;
  created_at: Date;
  responses: AgentLabMessageResponse[];
  attachments?: AgentLabAttachment[];
}

export interface AgentLabSession extends ExtensibleRecord {
  evaluation_source?: EvaluationLabSource | null;
  evaluation_runs?: EvaluationLabRunReference[];
  created_agents?: AgentLabCreatedAgent[];
  execution_issues?: string[];
  id: string;
  title: string;
  created_at: Date;
  updated_at: Date;
  candidates: AgentLabSessionCandidate[];
  source_conversation_id: string | null;
  source_seed: AgentLabSeedAudit | null;
  messages: AgentLabMessage[];
  messages_has_more: boolean;
  read_only: boolean;
  auto: AgentLabAutoState;
}

export interface AgentLabSessionListResponse extends ExtensibleRecord {
  sessions: AgentLabSession[];
  total: number;
  limit: number;
  offset: number;
}

export interface AgentLabCreateMessageResponse extends ExtensibleRecord {
  message: AgentLabMessage;
}

export interface AgentLabUpdateMessageResponse extends ExtensibleRecord {
  response: AgentLabStoredMessageResponse;
}

export type AgentLabTimelineMessageType = "message" | "event";

export type AgentLabTimelineMessageRole = "user" | "assistant" | "event";

export type AgentLabTimelineCallType = "agent" | "sub_agent" | "tool" | "phase";

export type AgentLabTimelineEventType =
  | "start"
  | "delta"
  | "refinement"
  | "end"
  | "error"
  | "event"
  | "history_compaction"
  | "message"
  | "approval_required"
  | "approval_pending"
  | "approval_approved"
  | "approval_denied"
  | "approval_modified"
  | "approval_timeout"
  | "approval_escalated"
  | "approval_bypassed"
  | "question_required"
  | "question_answered"
  | "question_timeout"
  | "question_cancelled";

export const AGENT_LAB_EXECUTION_STATUSES = [
  "queued",
  "pending",
  "running",
  "streaming",
  "waiting_for_user",
  "completed",
  "failed",
  "cancelled",
  "failed_partial",
  "cancelled_partial",
] as const;

export type AgentLabExecutionStatus = (typeof AGENT_LAB_EXECUTION_STATUSES)[number];

export type AgentLabMessageResponseStatus = AgentLabExecutionStatus | "idle" | "dispatch_pending";

export interface AgentLabContextUsageCategorySummary extends ExtensibleRecord {

  id: string;
  label: string;
  tokens: number;
  item_count: number | null;
}

export interface AgentLabContextUsageSummary extends ExtensibleRecord {
  version: 1;
  categories: AgentLabContextUsageCategorySummary[];
  detail_available: boolean;
  input_tokens: number | null;
  context_window_tokens: number | null;
  usage_ratio: number | null;
}

export interface AgentLabTimelineMessageMetadata extends ExtensibleRecord {
  provider: string | null;
  model: string | null;
  tokens: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
  cache_write_tokens: number | null;
  cost: number | null;
  total_cost_usd: number | null;
  input_cost_usd: number | null;
  output_cost_usd: number | null;
  cached_cost_usd: number | null;
  cache_write_cost_usd: number | null;
  duration: number | null;
  context_window_size: number | null;
  context_usage_percentage: number | null;
  context_usage: AgentLabContextUsageSummary | null;
  status: AgentLabExecutionStatus | null;
  stream_state: AgentLabExecutionStatus | null;
  partial: boolean | null;
  is_error: boolean | null;
  error_type: string | null;
  error_message: string | null;
}

export interface AgentLabTimelineDisplayConfig extends ExtensibleRecord {
  icon: string | null;
  icon_color: string | null;
  animation_type: string | null;
  title: string | null;
  duration_ms: number | null;
}

export interface AgentLabTimelineEventMetadata extends ExtensibleRecord {
  trace_phase: boolean | null;
  phase_name: string | null;
  role: string | null;
  call_type: AgentLabTimelineCallType | null;
  executable_type: string | null;
  executable_name: string | null;
  label: string | null;
  display_name: string | null;
  content_type: string | null;
  execution_status: AgentLabExecutionStatus | null;
  terminal_outcome: string | null;
}

export interface AgentLabTimelineEvent extends ExtensibleRecord {
  type: AgentLabTimelineEventType;
  call_id: string;
  parent_call_id: string | null;
  root_call_id: string;
  call_type: AgentLabTimelineCallType | null;
  call_name: string | null;
  content: unknown;
  display_config: AgentLabTimelineDisplayConfig | null;
  metadata: AgentLabTimelineEventMetadata;
  timestamp: Date | null;
  seq: number;
}

export interface AgentLabTimelineMessage extends ExtensibleRecord {
  type: AgentLabTimelineMessageType;
  id: string;
  role: AgentLabTimelineMessageRole;
  content: unknown;
  timestamp: Date | null;
  seq: number;
  metadata: AgentLabTimelineMessageMetadata;
  unifiedEvents: AgentLabTimelineEvent[];
  reasoningSummary: string | null;
  request_user_part_id: string | null;
  feedback_part_id: string | null;
  feedback_enabled: boolean | null;
  feedback: unknown;
  feedback_updated_at: Date | null;
}

export interface AgentLabTimelineResponse extends ExtensibleRecord {
  conversation: ConversationMetadata;
  messages: AgentLabTimelineMessage[];
  markers: ConversationMarker[];
}

export interface AgentLabTracePart extends ExtensibleRecord {
  id: string;
  part_type: string;
  seq: number;
  content: unknown;
  input_data: unknown;
  output_data: unknown;
  error_info: Record<string, unknown> | null;
  call_id: string | null;
  parent_call_id: string | null;
  root_call_id: string | null;
  tool_name: string | null;
  status: AgentLabExecutionStatus | null;
  started_at: Date | null;
  completed_at: Date | null;
  duration_ms: number | null;
  display_metadata: Record<string, unknown>;
  extra_metadata: Record<string, unknown>;
}

export interface AgentLabTraceUsage extends ExtensibleRecord {
  id: string;
  created_at: Date;
  usage_event_key: string;
  tenant_name: string;
  user_id: string | null;
  principal_type: string | null;
  agent_id: string | null;
  agent_name: string | null;
  conversation_id: string;
  call_id: string | null;
  provider: string | null;
  model_name: string | null;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  input_cost_usd: number;
  output_cost_usd: number;
  cached_cost_usd: number;
  cache_write_cost_usd: number;
  total_cost_usd: number;
  pricing_version: string | null;
  pricing_basis: Record<string, unknown>;
  duration_ms: number | null;
  success: boolean;
  error_type: string | null;
  metadata: Record<string, unknown>;
}

export interface AgentLabTraceCall extends ExtensibleRecord {
  call_id: string | null;
  usage_event_key: string | null;
  request_snapshot: Record<string, unknown> | null;
  usage: AgentLabTraceUsage | null;
  phase_timings: AgentLabTracePart[];
  child_parts: AgentLabTracePart[];
}

export interface AgentLabTraceResponse extends ExtensibleRecord {
  conversation_id: string;
  source: "llm_usage_events+llm_request_snapshots+conversation_parts";
  call_count: number;
  calls: AgentLabTraceCall[];
}

export const TERMINAL_EXECUTION_STATUSES = ["completed", "failed", "cancelled"] as const;

export type TerminalExecutionStatus = (typeof TERMINAL_EXECUTION_STATUSES)[number];

export const TERMINAL_EXECUTION_STATUS_SET = new Set<string>(TERMINAL_EXECUTION_STATUSES);

export function isTerminalExecutionStatus(
  status: string | null | undefined,
): status is TerminalExecutionStatus {
  return typeof status === "string" && TERMINAL_EXECUTION_STATUS_SET.has(status);
}

export interface BatchJob extends ExtensibleRecord {
  indexed_items?: number | null;
  empty_items?: number | null;
  failed_items?: number | null;
  id: string;
  status: string;
  total_items: number | null;
  progress: BatchProgress | null;
  created_by_user_id: string | null;
  created_at: Date | null;
  started_at: Date | null;
  completed_at: Date | null;
  error: string | null;
  metadata: Record<string, unknown> | null;
  done: boolean;
}

export interface BatchProgress extends ExtensibleRecord {
  processed: number;
  total: number;
  percent: number;
}

export interface BatchOutput extends ExtensibleRecord {
  id: string;
  status: string;
  results: Record<string, unknown>[];
  offset: number;
  limit: number;
  total: number;
  has_more: boolean;
  next_offset: number | null;
}

export function optionalStrictStringArray(
  raw: Record<string, unknown>,
  key: string,
): string[] | undefined {
  if (!(key in raw)) {
    return undefined;
  }
  const value = raw[key];
  if (!isStringArray(value)) {
    throw new TypeError(`${key} must be an array of strings`);
  }
  return [...value];
}

export function requiredStrictStringArray(raw: Record<string, unknown>, key: string): string[] {
  const value = optionalStrictStringArray(raw, key);
  if (value === undefined) throw new TypeError(`${key} is required`);
  return value;
}

export function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

export function parseAgentLabCandidate(value: unknown): AgentLabCandidate {
  const raw = asRecord(value, "AgentLabCandidate");
  return {
    ...raw,
    id: requireString(raw, "id"),
    kind: agentLabTargetKind(raw["kind"]),
    agent_id: requireString(raw, "agent_id"),
    parent_agent_id: agentLabNullableString(raw, "parent_agent_id"),
    name: requireString(raw, "name"),
    display_name: requireString(raw, "display_name"),
    description: agentLabStringWithDefault(raw, "description", ""),
    icon: agentLabNullableString(raw, "icon"),
    icon_display: agentLabNullableString(raw, "icon_display"),
    icon_color: agentLabNullableString(raw, "icon_color"),
    runtime_defaults:
      raw["runtime_defaults"] === null || raw["runtime_defaults"] === undefined
        ? null
        : parseAgentRuntimeOverrides(raw["runtime_defaults"]),
    runtime_overrides:
      raw["runtime_overrides"] === null || raw["runtime_overrides"] === undefined
        ? null
        : parseAgentRuntimeOverrides(raw["runtime_overrides"]),
    tool_count: agentLabRequiredInteger(raw, "tool_count", { minimum: 0 }),
    is_available: agentLabBooleanWithDefault(raw, "is_available", true),
  };
}

export function parseAgentLabSessionCandidate(value: unknown): AgentLabSessionCandidate {
  const raw = asRecord(value, "AgentLabSessionCandidate");
  return {
    ...parseAgentLabCandidate(raw),
    conversation_id: requireString(raw, "conversation_id"),
  };
}

export function parseAgentLabCandidateListResponse(value: unknown): AgentLabCandidateListResponse {
  const raw = asRecord(value, "AgentLabCandidateListResponse");
  return {
    ...raw,
    candidates: agentLabRecordArray(raw, "candidates").map(parseAgentLabCandidate),
  };
}

export function parseEvaluationSavedQuestionTurn(value: unknown): EvaluationSavedQuestionTurn {
  const raw = asRecord(value, "EvaluationQuestionTurn");
  const required =
    "required_tool_calls" in raw
      ? requireEvaluationToolNames(raw, "required_tool_calls")
      : undefined;
  const forbidden =
    "forbidden_tool_calls" in raw
      ? requireEvaluationToolNames(raw, "forbidden_tool_calls")
      : undefined;
  if (required?.some((name) => forbidden?.includes(name))) {
    throw new Error("required_tool_calls and forbidden_tool_calls must not overlap");
  }
  return {
    ...raw,
    question: requireString(raw, "question"),
    expected_answer: requireNullableStringField(raw, "expected_answer"),
    ...("turn_id" in raw ? { turn_id: requireEvaluationIdentifier(raw, "turn_id") } : {}),
    ...(required !== undefined ? { required_tool_calls: required } : {}),
    ...(forbidden !== undefined ? { forbidden_tool_calls: forbidden } : {}),
  };
}

export function parseEvaluationQuestionTurn(value: unknown): EvaluationQuestionTurn {
  const raw = asRecord(value, "EvaluationQuestionTurn");
  return {
    ...parseEvaluationSavedQuestionTurn(raw),
    expected_answer: requireString(raw, "expected_answer"),
  };
}

export function requireEvaluationIdentifier(raw: Record<string, unknown>, key: string): string | null {
  const value = requireNullableStringField(raw, key);
  if (value !== null && (value.length === 0 || value.length > 255 || value !== value.trim())) {
    throw new Error(`${key} must be an exact nonempty identifier of at most 255 characters`);
  }
  return value;
}

export function requireEvaluationToolNames(raw: Record<string, unknown>, key: string): string[] {
  const values = requireStringArrayField(raw, key);
  for (const value of values) requireEvaluationIdentifier({ [key]: value }, key);
  if (new Set(values).size !== values.length) throw new Error(`${key} must not contain duplicates`);
  return values;
}

export function parseEvaluationToolMock(value: unknown): EvaluationToolMock {
  const raw = asRecord(value, "EvaluationToolMock");
  if (!("response" in raw)) throw new Error("Mock response is required");
  return {
    tool_id: requireExactStringField(raw, "tool_id"),
    tool_name: requireExactStringField(raw, "tool_name"),
    contract_hash: requireExactStringField(raw, "contract_hash"),
    response: raw.response,
  };
}

export function parseEvaluationJudgeVerdict(value: unknown): EvaluationJudgeVerdict {
  const raw = asRecord(value, "EvaluationJudgeVerdict");
  return {
    ...raw,
    verdict: requireEnumField(raw, "verdict", ["pass", "fail"] as const),
    reason: requireString(raw, "reason"),
  };
}

export function parseEvaluationLabRunReference(value: unknown): EvaluationLabRunReference {
  const raw = asRecord(value, "EvaluationLabRunReference");
  return {
    run_id: requireString(raw, "run_id"),
    status: requireEnumField(raw, "status", EVALUATION_RUN_STATUSES),
    candidate_ids: requiredStrictStringArray(raw, "candidate_ids"),
    scope: requireEnumField(raw, "scope", ["attempt", "question_set"] as const),

    ...(raw["source_config_fingerprint"] !== undefined
      ? {
          source_config_fingerprint:
            raw["source_config_fingerprint"] === null
              ? null
              : requireExactStringField(raw, "source_config_fingerprint"),
        }
      : {}),
    ...(raw["validation_question_set_ids"] !== undefined
      ? {
          validation_question_set_ids:
            raw["validation_question_set_ids"] === null
              ? null
              : requireStringArrayField(raw, "validation_question_set_ids"),
        }
      : {}),
  };
}

export function parseEvaluationLabSource(value: unknown): EvaluationLabSource {
  const raw = asRecord(value, "EvaluationLabSource");
  return {
    run_id: requireString(raw, "run_id"),
    attempt_id: requireString(raw, "attempt_id"),
    question_id: requireString(raw, "question_id"),
    turns: requireRecordArrayField(raw, "turns").map(parseEvaluationQuestionTurn),
    ...("tool_mocks" in raw
      ? { tool_mocks: requireRecordArrayField(raw, "tool_mocks").map(parseEvaluationToolMock) }
      : {}),
    eval_environment: requireNullableStringField(raw, "eval_environment"),
    judge_model_id: requireString(raw, "judge_model_id"),
    judge_reasoning: parseReasoningConfig(raw["judge_reasoning"]),
    judge_max_tokens: requireIntegerField(raw, "judge_max_tokens"),
    runtime_overrides: parseAgentRuntimeOverrides(raw["runtime_overrides"]),
    verdict: raw["verdict"] === null ? null : parseEvaluationJudgeVerdict(raw["verdict"]),

    ...(raw["baseline_configuration_verified"] !== undefined
      ? {
          baseline_configuration_verified: requireBooleanField(
            raw,
            "baseline_configuration_verified",
          ),
        }
      : {}),
    ...(raw["request_overrides"] !== undefined
      ? { request_overrides: asRecord(raw["request_overrides"], "request_overrides") }
      : {}),
    ...(raw["source_config_fingerprint"] !== undefined
      ? {
          source_config_fingerprint:
            raw["source_config_fingerprint"] === null
              ? null
              : requireExactStringField(raw, "source_config_fingerprint"),
        }
      : {}),
  };
}

export function parseAgentLabSeed(value: unknown): AgentLabSeed {
  const raw = asRecord(value, "AgentLabSeed");
  return {
    ...parseAgentLabSeedAudit(raw),
    prompt: requireString(raw, "prompt"),
    response: requireString(raw, "response"),
    ...(raw["attachments"] === undefined
      ? {}
      : { attachments: requireRecordArrayField(raw, "attachments").map(parseAgentLabAttachment) }),
  };
}

export function parseAgentLabAttachment(value: unknown): AgentLabAttachment {
  const raw = asRecord(value, "AttachmentFileMetadata");
  assertOnlyKeys(
    raw,
    ["file_id", "original_name", "file_type", "file_size", "content_type"],
    "AttachmentFileMetadata",
  );
  return {
    file_id: requireString(raw, "file_id"),
    original_name: requireExactStringField(raw, "original_name"),
    file_type: requireExactStringField(raw, "file_type"),
    file_size: requireIntegerField(raw, "file_size", 0),
    content_type: requireNullableStringField(raw, "content_type"),
  };
}

export function parseAgentLabSeedAudit(value: unknown): AgentLabSeedAudit {
  const raw = asRecord(value, "AgentLabSeedAudit");
  return {
    ...raw,
    source_conversation_id: requireString(raw, "source_conversation_id"),
    source_assistant_part_id: requireString(raw, "source_assistant_part_id"),
    source_user_part_id: requireString(raw, "source_user_part_id"),
    source_agent_id: requireString(raw, "source_agent_id"),
    source_runtime_defaults:
      raw["source_runtime_defaults"] === null || raw["source_runtime_defaults"] === undefined
        ? null
        : parseAgentRuntimeOverrides(raw["source_runtime_defaults"]),
  };
}

export function parseAgentLabEffectiveConfig(value: unknown): AgentLabEffectiveConfig {
  const raw = asRecord(value, "AgentLabEffectiveConfig");
  return {
    ...raw,
    runtime_overrides: agentLabRecordWithDefault(raw, "runtime_overrides"),
    selected_tools: agentLabNullableStringArray(raw, "selected_tools"),
    skills: agentLabNullableStringArray(raw, "skills"),
    artifacts: agentLabNullableStringArray(raw, "artifacts"),
    prompt_blocks: agentLabNullableRecordArray(raw, "prompt_blocks"),
    prompt_block_removals: agentLabNullableStringArray(raw, "prompt_block_removals"),
  };
}

export function parseAgentLabConfigChange(value: unknown): AgentLabConfigChange {
  const raw = asRecord(value, "AgentLabConfigChange");
  if (!Object.hasOwn(raw, "value")) {
    throw new TypeError("AgentLabConfigChange.value is required");
  }
  const path = requireEnumField(raw, "path", AGENT_LAB_CHANGE_PATHS);
  const operation = requireEnumField(raw, "operation", AGENT_LAB_CONFIG_CHANGE_OPERATIONS);
  const rationale = requireString(raw, "rationale");
  if (path === "reasoning") {
    return { ...raw, path, operation, value: parseReasoningConfig(raw["value"]), rationale };
  }
  return { ...raw, path, operation, value: raw["value"], rationale };
}

export function parseAgentLabProposal(value: unknown): AgentLabProposal {
  const raw = asRecord(value, "AgentLabProposal");
  return {
    ...raw,
    id: requireString(raw, "id"),
    title: requireString(raw, "title"),
    hypothesis: requireString(raw, "hypothesis"),
    changes: agentLabRecordArray(raw, "changes").map(parseAgentLabConfigChange),
    effective_config: parseAgentLabEffectiveConfig(raw["effective_config"]),
    expected_tradeoffs: requireString(raw, "expected_tradeoffs"),
  };
}

export function parseAgentLabFeedback(value: unknown): AgentLabFeedback {
  const raw = asRecord(value, "AgentLabFeedback");
  return { ...raw, text: agentLabNullableString(raw, "text") };
}

export function parseAgentLabRecommendationAttempt(value: unknown): AgentLabRecommendationAttempt {
  const raw = asRecord(value, "AgentLabRecommendationAttempt");
  return {
    ...raw,
    id: requireString(raw, "id"),
    job_id: agentLabNullableString(raw, "job_id"),
    status: requireEnumField(raw, "status", AGENT_LAB_RECOMMENDATION_ATTEMPT_STATUSES),
    error: agentLabNullableString(raw, "error"),
    retry_of_attempt_id: agentLabNullableString(raw, "retry_of_attempt_id"),
  };
}

export function parseAgentLabStoredProposal(value: unknown): AgentLabStoredProposal {
  const raw = asRecord(value, "AgentLabStoredProposal");
  return {
    ...raw,
    proposal: parseAgentLabProposal(raw["proposal"]),
    status:
      raw["status"] === undefined
        ? "recommended"
        : requireEnumField(raw, "status", AGENT_LAB_PROPOSAL_STATUSES),
    revision:
      raw["revision"] === undefined ? 0 : agentLabRequiredInteger(raw, "revision", { minimum: 0 }),
    approved_candidate_id: agentLabNullableString(raw, "approved_candidate_id"),
  };
}

export function parseAgentLabAutoState(value: unknown): AgentLabAutoState {
  const raw = asRecord(value, "AgentLabAutoState");
  return {
    ...raw,
    mode:
      raw["mode"] === undefined
        ? "manual"
        : requireEnumField(raw, "mode", ["manual", "auto"] as const),
    feedback:
      raw["feedback"] === null || raw["feedback"] === undefined
        ? null
        : parseAgentLabFeedback(raw["feedback"]),
    attempt:
      raw["attempt"] === null || raw["attempt"] === undefined
        ? null
        : parseAgentLabRecommendationAttempt(raw["attempt"]),
    proposals: agentLabOptionalRecordArray(raw, "proposals").map(parseAgentLabStoredProposal),
  };
}

export function parseAgentLabPromotedAgent(value: unknown): AgentLabPromotedAgent {
  const raw = asRecord(value, "AgentLabPromotedAgent");
  return {
    ...raw,
    agent_id: requireString(raw, "agent_id"),
    name: requireString(raw, "name"),
    description: requireExactStringField(raw, "description"),
  };
}

export function parseAgentLabStoredMessageResponse(value: unknown): AgentLabStoredMessageResponse {
  const raw = asRecord(value, "AgentLabStoredMessageResponse");
  return {
    ...raw,
    candidate_id: requireString(raw, "candidate_id"),
    message_id: requireString(raw, "message_id"),
    content: agentLabStringWithDefault(raw, "content", ""),
    observed: agentLabBooleanWithDefault(raw, "observed", false),
    recommended: agentLabBooleanWithDefault(raw, "recommended", false),
    recommended_reason: agentLabNullableString(raw, "recommended_reason"),
    runtime_overrides:
      raw["runtime_overrides"] === null || raw["runtime_overrides"] === undefined
        ? null
        : parseAgentRuntimeOverrides(raw["runtime_overrides"]),
    effective_config:
      raw["effective_config"] === null || raw["effective_config"] === undefined
        ? null
        : parseAgentLabEffectiveConfig(raw["effective_config"]),
  };
}

export function parseAgentLabMessageResponse(value: unknown): AgentLabMessageResponse {
  const raw = asRecord(value, "AgentLabMessageResponse");
  return {
    ...parseAgentLabStoredMessageResponse(raw),
    status: agentLabMessageResponseStatus(raw["status"]),
    error_info:
      raw["error_info"] === null || raw["error_info"] === undefined
        ? null
        : asRecord(raw["error_info"], "AgentLabMessageResponse.error_info"),
  };
}

export function parseAgentLabMessage(value: unknown): AgentLabMessage {
  const raw = asRecord(value, "AgentLabMessage");
  return {
    ...raw,
    id: requireString(raw, "id"),
    prompt: requireString(raw, "prompt"),
    created_at: agentLabRequiredDate(raw, "created_at"),
    responses: agentLabRecordArray(raw, "responses").map(parseAgentLabMessageResponse),
    ...(raw["attachments"] === undefined
      ? {}
      : { attachments: requireRecordArrayField(raw, "attachments").map(parseAgentLabAttachment) }),
  };
}

export function parseAgentLabSession(value: unknown): AgentLabSession {
  const raw = asRecord(value, "AgentLabSession");
  return {
    ...raw,
    ...(raw["evaluation_source"] !== undefined
      ? {
          evaluation_source:
            raw["evaluation_source"] === null
              ? null
              : parseEvaluationLabSource(raw["evaluation_source"]),
        }
      : {}),
    ...(raw["evaluation_runs"] !== undefined
      ? {
          evaluation_runs: requireRecordArrayField(raw, "evaluation_runs").map(
            parseEvaluationLabRunReference,
          ),
        }
      : {}),
    ...(raw["created_agents"] !== undefined
      ? {
          created_agents: requireRecordArrayField(raw, "created_agents").map((item) => ({
            ...parseAgentLabPromotedAgent(item),
            candidate_id: requireString(item, "candidate_id"),
          })),
        }
      : {}),
    ...(raw["execution_issues"] !== undefined
      ? { execution_issues: requireStringArrayField(raw, "execution_issues") }
      : {}),
    id: requireString(raw, "id"),
    title: requireString(raw, "title"),
    created_at: agentLabRequiredDate(raw, "created_at"),
    updated_at: agentLabRequiredDate(raw, "updated_at"),
    candidates: agentLabRecordArray(raw, "candidates").map(parseAgentLabSessionCandidate),
    source_conversation_id: agentLabNullableString(raw, "source_conversation_id"),
    source_seed:
      raw["source_seed"] === null || raw["source_seed"] === undefined
        ? null
        : parseAgentLabSeedAudit(raw["source_seed"]),
    messages: agentLabOptionalRecordArray(raw, "messages").map(parseAgentLabMessage),
    messages_has_more: agentLabBooleanWithDefault(raw, "messages_has_more", false),
    read_only: agentLabBooleanWithDefault(raw, "read_only", false),
    auto:
      raw["auto"] === undefined ? parseAgentLabAutoState({}) : parseAgentLabAutoState(raw["auto"]),
  };
}

export function parseAgentLabCreateMessageResponse(value: unknown): AgentLabCreateMessageResponse {
  const raw = asRecord(value, "AgentLabCreateMessageResponse");
  return {
    ...raw,
    message: parseAgentLabMessage(raw["message"]),
  };
}

export function parseAgentLabUpdateMessageResponse(value: unknown): AgentLabUpdateMessageResponse {
  const raw = asRecord(value, "AgentLabUpdateMessageResponse");
  return {
    ...raw,
    response: parseAgentLabStoredMessageResponse(raw["response"]),
  };
}

export function parseAgentLabTimelineResponse(value: unknown): AgentLabTimelineResponse {
  const raw = asRecord(value, "AgentLabTimelineResponse");
  return {
    ...raw,
    conversation: parseConversationMetadata(raw["conversation"]),
    messages: agentLabRecordArray(raw, "messages").map(parseAgentLabTimelineMessage),
    markers: agentLabOptionalRecordArray(raw, "markers").map(parseConversationMarker),
  };
}

export function parseAgentLabTraceResponse(value: unknown): AgentLabTraceResponse {
  const raw = asRecord(value, "AgentLabTraceResponse");
  const source = raw["source"];
  if (source !== "llm_usage_events+llm_request_snapshots+conversation_parts") {
    throw new TypeError("Agent Lab trace source was invalid");
  }
  return {
    ...raw,
    conversation_id: requireString(raw, "conversation_id"),
    source,
    call_count: agentLabRequiredInteger(raw, "call_count", { minimum: 0 }),
    calls: agentLabRecordArray(raw, "calls").map(parseAgentLabTraceCall),
  };
}

export function parseAgentLabTimelineMessage(value: unknown): AgentLabTimelineMessage {
  const raw = asRecord(value, "AgentLabTimelineMessage");
  return {
    ...raw,
    type: agentLabTimelineMessageType(raw["type"]),
    id: requireString(raw, "id"),
    role: agentLabTimelineMessageRole(raw["role"]),
    content: raw["content"],
    timestamp: agentLabNullableDate(raw, "timestamp"),
    seq: agentLabRequiredInteger(raw, "seq", { minimum: 0 }),
    metadata: parseAgentLabTimelineMessageMetadata(raw["metadata"]),
    unifiedEvents: agentLabOptionalRecordArray(raw, "unifiedEvents").map(
      parseAgentLabTimelineEvent,
    ),
    reasoningSummary: agentLabNullableString(raw, "reasoningSummary"),
    request_user_part_id: agentLabNullableString(raw, "request_user_part_id"),
    feedback_part_id: agentLabNullableString(raw, "feedback_part_id"),
    feedback_enabled: agentLabNullableBoolean(raw, "feedback_enabled"),
    feedback: raw["feedback"] ?? null,
    feedback_updated_at: agentLabNullableDate(raw, "feedback_updated_at"),
  };
}

export function parseAgentLabTimelineMessageMetadata(value: unknown): AgentLabTimelineMessageMetadata {
  const raw =
    value === undefined || value === null ? {} : asRecord(value, "AgentLabTimelineMessageMetadata");
  return {
    ...raw,
    provider: agentLabNullableString(raw, "provider"),
    model: agentLabNullableString(raw, "model"),
    tokens: agentLabNullableNumber(raw, "tokens"),
    input_tokens: agentLabNullableNumber(raw, "input_tokens"),
    output_tokens: agentLabNullableNumber(raw, "output_tokens"),
    cached_tokens: agentLabNullableNumber(raw, "cached_tokens"),
    cache_write_tokens: agentLabNullableNumber(raw, "cache_write_tokens"),
    cost: agentLabNullableNumber(raw, "cost"),
    total_cost_usd: agentLabNullableNumber(raw, "total_cost_usd"),
    input_cost_usd: agentLabNullableNumber(raw, "input_cost_usd"),
    output_cost_usd: agentLabNullableNumber(raw, "output_cost_usd"),
    cached_cost_usd: agentLabNullableNumber(raw, "cached_cost_usd"),
    cache_write_cost_usd: agentLabNullableNumber(raw, "cache_write_cost_usd"),
    duration: agentLabNullableNumber(raw, "duration"),
    context_window_size: agentLabNullableNumber(raw, "context_window_size"),
    context_usage_percentage: agentLabNullableNumber(raw, "context_usage_percentage"),
    context_usage:
      raw["context_usage"] === undefined || raw["context_usage"] === null
        ? null
        : parseAgentLabContextUsageSummary(raw["context_usage"]),
    status: agentLabExecutionStatus(raw["status"], "status"),
    stream_state: agentLabExecutionStatus(raw["stream_state"], "stream_state"),
    partial: agentLabNullableBoolean(raw, "partial"),
    is_error: agentLabNullableBoolean(raw, "is_error"),
    error_type: agentLabNullableString(raw, "error_type"),
    error_message: agentLabNullableString(raw, "error_message"),
  };
}

export function parseAgentLabTimelineEvent(value: unknown): AgentLabTimelineEvent {
  const raw = asRecord(value, "AgentLabTimelineEvent");
  return {
    ...raw,
    type: agentLabTimelineEventType(raw["type"]),
    call_id: requireString(raw, "call_id"),
    parent_call_id: agentLabNullableString(raw, "parent_call_id"),
    root_call_id: requireString(raw, "root_call_id"),
    call_type: agentLabTimelineCallType(raw["call_type"]),
    call_name: agentLabNullableString(raw, "call_name"),
    content: raw["content"],
    display_config:
      raw["display_config"] === undefined || raw["display_config"] === null
        ? null
        : parseAgentLabTimelineDisplayConfig(raw["display_config"]),
    metadata: parseAgentLabTimelineEventMetadata(raw["metadata"]),
    timestamp: agentLabNullableDate(raw, "timestamp"),
    seq: agentLabRequiredInteger(raw, "seq", { minimum: 0 }),
  };
}

export function parseAgentLabTimelineDisplayConfig(value: unknown): AgentLabTimelineDisplayConfig {
  const raw = asRecord(value, "AgentLabTimelineDisplayConfig");
  return {
    ...raw,
    icon: agentLabNullableString(raw, "icon"),
    icon_color: agentLabNullableString(raw, "icon_color"),
    animation_type: agentLabNullableString(raw, "animation_type"),
    title: agentLabNullableString(raw, "title"),
    duration_ms: agentLabNullableNumber(raw, "duration_ms"),
  };
}

export function parseAgentLabTimelineEventMetadata(value: unknown): AgentLabTimelineEventMetadata {
  const raw =
    value === undefined || value === null ? {} : asRecord(value, "AgentLabTimelineEventMetadata");
  return {
    ...raw,
    trace_phase: agentLabNullableBoolean(raw, "trace_phase"),
    phase_name: agentLabNullableString(raw, "phase_name"),
    role: agentLabNullableString(raw, "role"),
    call_type: agentLabTimelineCallType(raw["call_type"]),
    executable_type: agentLabNullableString(raw, "executable_type"),
    executable_name: agentLabNullableString(raw, "executable_name"),
    label: agentLabNullableString(raw, "label"),
    display_name: agentLabNullableString(raw, "display_name"),
    content_type: agentLabNullableString(raw, "content_type"),
    execution_status: agentLabExecutionStatus(raw["execution_status"], "execution_status"),
    terminal_outcome: agentLabNullableString(raw, "terminal_outcome"),
  };
}

export function parseAgentLabTraceCall(value: unknown): AgentLabTraceCall {
  const raw = asRecord(value, "AgentLabTraceCall");
  return {
    ...raw,
    call_id: agentLabNullableString(raw, "call_id"),
    usage_event_key: agentLabNullableString(raw, "usage_event_key"),
    request_snapshot: agentLabNullableRecord(raw, "request_snapshot"),
    usage:
      raw["usage"] === undefined || raw["usage"] === null
        ? null
        : parseAgentLabTraceUsage(raw["usage"]),
    phase_timings: agentLabOptionalRecordArray(raw, "phase_timings").map(parseAgentLabTracePart),
    child_parts: agentLabOptionalRecordArray(raw, "child_parts").map(parseAgentLabTracePart),
  };
}

export function parseAgentLabTraceUsage(value: unknown): AgentLabTraceUsage {
  const raw = asRecord(value, "AgentLabTraceUsage");
  return {
    ...raw,
    id: requireString(raw, "id"),
    created_at: agentLabRequiredDate(raw, "created_at"),
    usage_event_key: requireString(raw, "usage_event_key"),
    tenant_name: requireString(raw, "tenant_name"),
    user_id: agentLabNullableString(raw, "user_id"),
    principal_type: agentLabNullableString(raw, "principal_type"),
    agent_id: agentLabNullableString(raw, "agent_id"),
    agent_name: agentLabNullableString(raw, "agent_name"),
    conversation_id: requireString(raw, "conversation_id"),
    call_id: agentLabNullableString(raw, "call_id"),
    provider: agentLabNullableString(raw, "provider"),
    model_name: agentLabNullableString(raw, "model_name"),
    input_tokens: agentLabRequiredNumber(raw, "input_tokens"),
    output_tokens: agentLabRequiredNumber(raw, "output_tokens"),
    cached_tokens: agentLabRequiredNumber(raw, "cached_tokens"),
    cache_write_tokens: agentLabRequiredNumber(raw, "cache_write_tokens"),
    reasoning_tokens: agentLabRequiredNumber(raw, "reasoning_tokens"),
    input_cost_usd: agentLabRequiredNumber(raw, "input_cost_usd"),
    output_cost_usd: agentLabRequiredNumber(raw, "output_cost_usd"),
    cached_cost_usd: agentLabRequiredNumber(raw, "cached_cost_usd"),
    cache_write_cost_usd: agentLabRequiredNumber(raw, "cache_write_cost_usd"),
    total_cost_usd: agentLabRequiredNumber(raw, "total_cost_usd"),
    pricing_version: agentLabNullableString(raw, "pricing_version"),
    pricing_basis: agentLabRecordWithDefault(raw, "pricing_basis"),
    duration_ms: agentLabNullableNumber(raw, "duration_ms"),
    success: agentLabRequiredBoolean(raw, "success"),
    error_type: agentLabNullableString(raw, "error_type"),
    metadata: agentLabRecordWithDefault(raw, "metadata"),
  };
}

export function parseAgentLabTracePart(value: unknown): AgentLabTracePart {
  const raw = asRecord(value, "AgentLabTracePart");
  return {
    ...raw,
    id: requireString(raw, "id"),
    part_type: requireString(raw, "part_type"),
    seq: agentLabRequiredInteger(raw, "seq", { minimum: 0 }),
    content: raw["content"],
    input_data: raw["input_data"],
    output_data: raw["output_data"],
    error_info: agentLabNullableRecord(raw, "error_info"),
    call_id: agentLabNullableString(raw, "call_id"),
    parent_call_id: agentLabNullableString(raw, "parent_call_id"),
    root_call_id: agentLabNullableString(raw, "root_call_id"),
    tool_name: agentLabNullableString(raw, "tool_name"),
    status: agentLabExecutionStatus(raw["status"], "status"),
    started_at: agentLabNullableDate(raw, "started_at"),
    completed_at: agentLabNullableDate(raw, "completed_at"),
    duration_ms: agentLabNullableNumber(raw, "duration_ms"),
    display_metadata: agentLabRecordWithDefault(raw, "display_metadata"),
    extra_metadata: agentLabRecordWithDefault(raw, "extra_metadata"),
  };
}

export function parseAgentLabContextUsageSummary(value: unknown): AgentLabContextUsageSummary {
  const raw = asRecord(value, "AgentLabContextUsageSummary");
  agentLabVersionOne(raw);
  return {
    ...raw,
    version: 1,
    categories: agentLabRecordArray(raw, "categories").map(
      parseAgentLabContextUsageCategorySummary,
    ),
    detail_available: agentLabRequiredBoolean(raw, "detail_available"),
    input_tokens: agentLabNullableInteger(raw, "input_tokens"),
    context_window_tokens: agentLabNullableInteger(raw, "context_window_tokens"),
    usage_ratio: agentLabNullableNumber(raw, "usage_ratio"),
  };
}

export function parseAgentLabContextUsageCategorySummary(
  value: unknown,
): AgentLabContextUsageCategorySummary {
  const raw = asRecord(value, "AgentLabContextUsageCategorySummary");
  return {
    ...raw,
    id: requireString(raw, "id"),
    label: requireString(raw, "label"),
    tokens: agentLabRequiredInteger(raw, "tokens", { minimum: 0 }),
    item_count: agentLabNullableInteger(raw, "item_count"),
  };
}

export function agentLabTargetKind(value: unknown): AgentLabCandidateKind {
  if (value === "agent" || value === "sub_agent") return value;
  throw new TypeError("Agent Lab candidate kind must be 'agent' or 'sub_agent'");
}

export function agentLabTimelineMessageType(value: unknown): AgentLabTimelineMessageType {
  if (value === "message" || value === "event") return value;
  throw new TypeError("Agent Lab timeline message type was invalid");
}

export function agentLabTimelineMessageRole(value: unknown): AgentLabTimelineMessageRole {
  if (value === "user" || value === "assistant" || value === "event") return value;
  throw new TypeError("Agent Lab timeline message role was invalid");
}

export const AGENT_LAB_TIMELINE_EVENT_TYPES = new Set<AgentLabTimelineEventType>([
  "start",
  "delta",
  "refinement",
  "end",
  "error",
  "event",
  "history_compaction",
  "message",
  "approval_required",
  "approval_pending",
  "approval_approved",
  "approval_denied",
  "approval_modified",
  "approval_timeout",
  "approval_escalated",
  "approval_bypassed",
  "question_required",
  "question_answered",
  "question_timeout",
  "question_cancelled",
]);

export function agentLabTimelineEventType(value: unknown): AgentLabTimelineEventType {
  if (
    typeof value === "string" &&
    AGENT_LAB_TIMELINE_EVENT_TYPES.has(value as AgentLabTimelineEventType)
  ) {
    return value as AgentLabTimelineEventType;
  }
  throw new TypeError("Agent Lab timeline event type was invalid");
}

export function agentLabTimelineCallType(value: unknown): AgentLabTimelineCallType | null {
  if (value === undefined || value === null) return null;
  if (value === "agent" || value === "sub_agent" || value === "tool" || value === "phase") {
    return value;
  }
  throw new TypeError("Agent Lab timeline call type was invalid");
}

export const AGENT_LAB_EXECUTION_STATUS_SET = new Set<AgentLabExecutionStatus>([
  "queued",
  "pending",
  "running",
  "streaming",
  "waiting_for_user",
  "completed",
  "failed",
  "cancelled",
  "failed_partial",
  "cancelled_partial",
]);

export function agentLabExecutionStatus(value: unknown, field: string): AgentLabExecutionStatus | null {
  if (value === undefined || value === null) return null;
  if (
    typeof value === "string" &&
    AGENT_LAB_EXECUTION_STATUS_SET.has(value as AgentLabExecutionStatus)
  ) {
    return value as AgentLabExecutionStatus;
  }
  throw new TypeError(`${field} was not a valid Agent Lab execution status`);
}

export function agentLabMessageResponseStatus(value: unknown): AgentLabMessageResponseStatus | null {
  if (value === undefined || value === null) return null;
  if (value === "idle" || value === "dispatch_pending") return value;
  return agentLabExecutionStatus(value, "status");
}

export function agentLabRecordArray(raw: Record<string, unknown>, key: string): Record<string, unknown>[] {
  const value = raw[key];
  if (!Array.isArray(value)) throw new TypeError(`${key} must be an array`);
  return value.map((item, index) => asRecord(item, `${key}[${index}]`));
}

export function agentLabOptionalRecordArray(
  raw: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] {
  if (raw[key] === undefined) return [];
  return agentLabRecordArray(raw, key);
}

export function agentLabNullableRecordArray(
  raw: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] | null {
  if (raw[key] === undefined || raw[key] === null) return null;
  return agentLabRecordArray(raw, key);
}

export function agentLabNullableStringArray(raw: Record<string, unknown>, key: string): string[] | null {
  const value = raw[key];
  if (value === undefined || value === null) return null;
  if (!Array.isArray(value) || !value.every((item) => typeof item === "string")) {
    throw new TypeError(`${key} must be an array of strings or null`);
  }
  return [...value];
}

export function agentLabRequiredDate(raw: Record<string, unknown>, key: string): Date {
  const value = dateOrNull(raw[key]);
  if (value === null) throw new TypeError(`${key} must be a valid timestamp`);
  return value;
}

export function agentLabNullableDate(raw: Record<string, unknown>, key: string): Date | null {
  const source = raw[key];
  if (source === undefined || source === null) return null;
  const value = dateOrNull(source);
  if (value === null) throw new TypeError(`${key} must be a valid timestamp or null`);
  return value;
}

export function agentLabRequiredNumber(raw: Record<string, unknown>, key: string): number {
  const value = raw[key];
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${key} must be a finite number`);
  }
  return value;
}

export function agentLabNullableNumber(raw: Record<string, unknown>, key: string): number | null {
  if (raw[key] === undefined || raw[key] === null) return null;
  return agentLabRequiredNumber(raw, key);
}

export function agentLabRequiredInteger(
  raw: Record<string, unknown>,
  key: string,
  options: { minimum?: number } = {},
): number {
  const value = agentLabRequiredNumber(raw, key);
  if (!Number.isInteger(value) || (options.minimum !== undefined && value < options.minimum)) {
    throw new TypeError(
      `${key} must be an integer${options.minimum === undefined ? "" : ` >= ${options.minimum}`}`,
    );
  }
  return value;
}

export function agentLabNullableInteger(raw: Record<string, unknown>, key: string): number | null {
  if (raw[key] === undefined || raw[key] === null) return null;
  return agentLabRequiredInteger(raw, key, { minimum: 0 });
}

export function agentLabRequiredBoolean(raw: Record<string, unknown>, key: string): boolean {
  const value = raw[key];
  if (typeof value !== "boolean") throw new TypeError(`${key} must be a boolean`);
  return value;
}

export function agentLabNullableBoolean(raw: Record<string, unknown>, key: string): boolean | null {
  if (raw[key] === undefined || raw[key] === null) return null;
  return agentLabRequiredBoolean(raw, key);
}

export function agentLabBooleanWithDefault(
  raw: Record<string, unknown>,
  key: string,
  fallback: boolean,
): boolean {
  return raw[key] === undefined ? fallback : agentLabRequiredBoolean(raw, key);
}

export function agentLabNullableString(raw: Record<string, unknown>, key: string): string | null {
  const value = raw[key];
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") throw new TypeError(`${key} must be a string or null`);
  return value;
}

export function agentLabStringWithDefault(
  raw: Record<string, unknown>,
  key: string,
  fallback: string,
): string {
  if (raw[key] === undefined) return fallback;
  const value = raw[key];
  if (typeof value !== "string") throw new TypeError(`${key} must be a string`);
  return value;
}

export function agentLabNullableRecord(
  raw: Record<string, unknown>,
  key: string,
): Record<string, unknown> | null {
  if (raw[key] === undefined || raw[key] === null) return null;
  return asRecord(raw[key], key);
}

export function agentLabRecordWithDefault(
  raw: Record<string, unknown>,
  key: string,
): Record<string, unknown> {
  if (raw[key] === undefined) return {};
  return asRecord(raw[key], key);
}

export function agentLabVersionOne(raw: Record<string, unknown>): void {
  if (raw["version"] !== 1) throw new TypeError("Agent Lab context usage version must be 1");
}

export function parseBatchJob(value: unknown): BatchJob {
  const raw = asRecord(value, "BatchJob");
  const status = requireString(raw, "status");
  return {
    ...raw,
    id: requireString(raw, "id"),
    status,
    ...(raw["indexed_items"] === undefined || raw["indexed_items"] === null
      ? {}
      : { indexed_items: requireIntegerField(raw, "indexed_items", 0) }),
    ...(raw["empty_items"] === undefined || raw["empty_items"] === null
      ? {}
      : { empty_items: requireIntegerField(raw, "empty_items", 0) }),
    ...(raw["failed_items"] === undefined || raw["failed_items"] === null
      ? {}
      : { failed_items: requireIntegerField(raw, "failed_items", 0) }),
    total_items: optionalNumber(raw["total_items"]),
    progress:
      raw["progress"] === undefined || raw["progress"] === null
        ? null
        : parseBatchProgress(raw["progress"]),
    created_by_user_id: optionalString(raw["created_by_user_id"]),
    created_at: dateOrNull(raw["created_at"]),
    started_at: dateOrNull(raw["started_at"]),
    completed_at: dateOrNull(raw["completed_at"]),
    error: optionalString(raw["error"]),
    metadata:
      raw["metadata"] === undefined || raw["metadata"] === null
        ? null
        : objectDefault(raw["metadata"]),
    done: isTerminalExecutionStatus(status),
  };
}

export function parseBatchProgress(value: unknown): BatchProgress {
  const raw = asRecord(value, "BatchProgress");
  return {
    ...raw,
    processed: numberDefault(raw["processed"], 0),
    total: numberDefault(raw["total"], 0),
    percent: numberDefault(raw["percent"], 0),
  };
}

export function parseBatchOutput(value: unknown): BatchOutput {
  const raw = asRecord(value, "BatchOutput");
  return {
    ...raw,
    id: requireString(raw, "id"),
    status: requireString(raw, "status"),
    results: objectArray(raw["results"]),
    offset: numberDefault(raw["offset"], 0),
    limit: numberDefault(raw["limit"], 0),
    total: numberDefault(raw["total"], 0),
    has_more: booleanDefault(raw["has_more"], false),
    next_offset: optionalNumber(raw["next_offset"]),
  };
}

export type EvaluationConfigurationCounts = import("@es-agentflow/sdk").EvaluationConfigurationCounts;

export type EvaluationConfigurationSummary = import("@es-agentflow/sdk").EvaluationConfigurationSummary;
