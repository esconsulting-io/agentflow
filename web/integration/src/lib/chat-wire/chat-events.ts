import { dateOrNull, isRecord, optionalBoolean, optionalNumber, optionalString } from "./wire-values.js";

export interface BaseEvent {
  call_id: string;
  parent_call_id: string | null;
  root_call_id: string | null;
  seq: number | null;
  timestamp: Date | null;
  compare_group_id: string | null;
  variant_index: number | null;
  raw: Record<string, unknown>;
  [key: string]: unknown;
}

interface BaseFields {
  call_id: string;
  parent_call_id: string | null;
  root_call_id: string | null;
  seq: number | null;
  timestamp: Date | null;
  compare_group_id: string | null;
  variant_index: number | null;
  raw: Record<string, unknown>;
}

export interface TextDelta extends BaseEvent {
  type: "text_delta";
  text: string;
}

export interface ReasoningDelta extends BaseEvent {
  type: "reasoning_delta";
  text: string;
  reasoning_summary_index: number | null;
  reasoning_item_id: string | null;
}

export interface ToolCallStarted extends BaseEvent {
  type: "tool_call_started";
  name: string;
  arguments: unknown;
}

export interface ToolCallCompleted extends BaseEvent {
  type: "tool_call_completed";
  name: string;
  result: unknown;
  duration_ms: number | null;
}

export interface SubAgentStarted extends BaseEvent {
  type: "subagent_started";
  subagent: string;
  input: unknown;
}

export interface SubAgentCompleted extends BaseEvent {
  type: "subagent_completed";
  subagent: string;
  result: unknown;
  duration_ms: number | null;
}

export interface AgentStarted extends BaseEvent {
  type: "agent_started";
  agent: string;
  input: unknown;
}

export interface FinalResponse extends BaseEvent {
  type: "final_response";
  agent: string | null;
  text: string;
  result: unknown;
  reasoning_summary: string | null;
  metrics: Record<string, unknown>;
}

export interface ApprovalRequired extends BaseEvent {
  type: "approval_required";
  approval_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  timeout: number | null;
  conversation_id: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export type ApprovalResolvedDecision =
  | "pending"
  | "approved"
  | "denied"
  | "modified"
  | "timeout"
  | "bypassed"
  | "cancelled"
  | "escalated";

export type ApprovalResolution =
  | "pending"
  | "approved"
  | "denied"
  | "modified"
  | "timeout"
  | "bypassed"
  | "cancelled"
  | "escalated";

export interface ApprovalResolved extends BaseEvent {
  type: "approval_resolved";
  approval_id: string | null;

  resolution: ApprovalResolution;
  decision: ApprovalResolvedDecision;
  reason: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface QuestionRequired extends BaseEvent {
  type: "question_required";
  question_id: string;
  question: string;
  questions: Record<string, unknown>[];
  prompt: string | null;
  timeout: number | null;
  conversation_id: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export type QuestionResolution = "answered" | "skipped" | "timeout" | "cancelled";

export interface QuestionResolved extends BaseEvent {
  type: "question_resolved";
  question_id: string | null;

  resolution: QuestionResolution;

  status: QuestionResolution;
  answer: unknown;
  answers: Record<string, unknown> | null;
  responder: string | null;
  reason: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface RefinementEvent extends BaseEvent {
  type: "refinement";
  attempt: number | null;
  max_attempts: number | null;
  reason: string | null;
  content: Record<string, unknown>;
}

export interface StreamAccepted extends BaseEvent {
  type: "stream_accepted";
  terminal: boolean;
  conversation_id: string | null;
  message_id: string | null;
  run_id: string | null;
  recovery_stream: string | null;
  content: Record<string, unknown>;
}

export interface StreamRunStarted extends BaseEvent {
  type: "stream_run_started";
  terminal: boolean;
  conversation_id: string | null;
  message_id: string | null;
  run_id: string | null;
  recovery_stream: string | null;
  content: Record<string, unknown>;
}

export interface RunCancelled extends BaseEvent {
  type: "run_cancelled";
  terminal: true;
  terminal_reason: "cancelled";
  conversation_id: string | null;
  message_id: string | null;
  run_id: string | null;
  recovery_stream: string | null;
  status: "cancelled";
  reason: string | null;
  content: Record<string, unknown>;
}

export interface StreamDetached extends BaseEvent {
  type: "stream_detached";
  terminal: boolean;
  reason: string | null;
  conversation_id: string | null;
  recovery_stream: string | null;
  message: string | null;
  content: Record<string, unknown>;
}

export interface StreamRecovery extends BaseEvent {
  type: "stream_recovery";
  terminal: boolean;
  conversation_id: string | null;
  message_id: string | null;
  recovery_stream: string | null;
  already_processed: boolean;
  in_progress: boolean;
  run_status: string | null;
  message: string | null;
  assistant_message: string | null;
  assistant_part_id: string | null;
  error: unknown;
  content: Record<string, unknown>;
}

export interface SubscriberOverrun extends BaseEvent {
  type: "subscriber_overrun";
  terminal: boolean;
  needs_resync: boolean;
  content: Record<string, unknown>;
}

export type ArtifactStatusType = "artifact_started" | "artifact_completed" | "artifact_error";

export interface ArtifactStatus extends BaseEvent {
  type: ArtifactStatusType;
  artifact_id: string | null;
  artifact_type: string | null;
  status: string | null;
  conversation_id: string | null;
  content: Record<string, unknown>;
}

export interface ArtifactProgress extends BaseEvent {
  type: "artifact_progress";
  artifact_id: string | null;
  artifact_type: string | null;
  progress: number | null;
  status: string | null;
  conversation_id: string | null;
  content: Record<string, unknown>;
}

export interface ArtifactResultDelta extends BaseEvent {
  type: "artifact_result_delta";
  artifact_id: string | null;
  artifact_type: string | null;
  conversation_id: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface ToolProgress extends BaseEvent {
  type: "tool_progress";
  name: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface ToolResultDelta extends BaseEvent {
  type: "tool_result_delta";
  name: string | null;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface ErrorEvent extends BaseEvent {
  type: "error";
  message: string;
  code: string | null;
  error_source: "provider" | "tool" | "auth" | "agentflow" | null;
  error_category: string | null;
  retryable: boolean | null;
  provider: string | null;
  model: string | null;
  retry_after_seconds: number | null;
  request_id: string | null;
}

export interface RawEvent extends BaseEvent {
  type: "raw";
  wire_type: string;
  content: unknown;
  metadata: Record<string, unknown>;
}

export type Event =
  | TextDelta
  | ReasoningDelta
  | ToolCallStarted
  | ToolCallCompleted
  | SubAgentStarted
  | SubAgentCompleted
  | AgentStarted
  | FinalResponse
  | ApprovalRequired
  | ApprovalResolved
  | QuestionRequired
  | QuestionResolved
  | RefinementEvent
  | StreamAccepted
  | StreamRunStarted
  | RunCancelled
  | StreamDetached
  | StreamRecovery
  | SubscriberOverrun
  | ArtifactStatus
  | ArtifactProgress
  | ArtifactResultDelta
  | ToolProgress
  | ToolResultDelta
  | ErrorEvent
  | RawEvent;

const TOOL_ROLES = new Set(["tool", "sub_tool"]);

const SUB_AGENT_ROLES = new Set(["sub_agent", "sub-agent", "subagent"]);

const APPROVAL_RESOLVED_TYPES = new Set([
  "approval_pending",
  "approval_approved",
  "approval_denied",
  "approval_modified",
  "approval_timeout",
  "approval_cancelled",
  "approval_bypassed",
  "approval_escalated",
]);

const QUESTION_RESOLVED_TYPES = new Set([
  "question_answered",
  "question_timeout",
  "question_cancelled",
]);

const RUN_CANCELLED_TYPES = new Set([
  "run_cancelled",
  "stream_run_cancelled",
  "stream_cancelled",
  "cancelled",
]);

const LIVE_DELTA_CONTENT_TYPES = new Set([
  "tool_progress",
  "tool_result_delta",
  "artifact_progress",
  "artifact_result_delta",
]);

export function parseEvent(payload: Record<string, unknown>): Event {
  const wireType = payload["type"];
  if (typeof wireType !== "string") {
    return raw(payload, String(wireType));
  }

  const base = baseFields(payload);
  const content = payload["content"];
  const metadata = isRecord(payload["metadata"]) ? payload["metadata"] : {};

  if (wireType === "delta") {
    if (typeof content === "string") {
      if (metadata["content_type"] === "reasoning") {
        return {
          ...base,
          type: "reasoning_delta",
          text: content,
          reasoning_summary_index: optionalNumber(metadata["reasoning_summary_index"]),
          reasoning_item_id: optionalString(metadata["reasoning_item_id"]),
        };
      }
      return { ...base, type: "text_delta", text: content };
    }
    if (isRecord(content)) {
      const liveContentType = liveDeltaContentType(content, metadata);
      const name = displayName(content, metadata);
      if (liveContentType === "tool_progress") {
        return { ...base, type: "tool_progress", name: name || null, content, metadata };
      }
      if (liveContentType === "tool_result_delta") {
        return { ...base, type: "tool_result_delta", name: name || null, content, metadata };
      }
      if (liveContentType === "artifact_progress") {
        return artifactProgress(content, base);
      }
      if (liveContentType === "artifact_result_delta") {
        return {
          ...base,
          type: "artifact_result_delta",
          artifact_id: optionalString(content["artifact_id"] ?? content["id"]),
          artifact_type: optionalString(content["artifact_type"]),
          conversation_id: optionalString(content["conversation_id"]),
          content,
          metadata,
        };
      }
    }
    return raw(payload, wireType);
  }

  if (wireType === "start") {
    if (!isRecord(content)) {
      return raw(payload, wireType);
    }
    const role = eventRole(content, metadata);
    const name = displayName(content, metadata);
    const input = content["input"];
    if (typeof role === "string" && TOOL_ROLES.has(role)) {
      return {
        ...base,
        type: "tool_call_started",
        name,
        arguments: maybeJson(input),
      };
    }
    if (role !== null && SUB_AGENT_ROLES.has(role)) {
      return { ...base, type: "subagent_started", subagent: name, input };
    }
    if (role === "agent") {
      return { ...base, type: "agent_started", agent: name, input };
    }
    return raw(payload, wireType);
  }

  if (wireType === "end") {
    if (!isRecord(content)) {
      return raw(payload, wireType);
    }
    const result = content["result"];
    const durationMs = coerceDurationMs(content["duration"]);
    const metrics = Object.fromEntries(Object.entries(content).filter(([key]) => key !== "result"));
    const role = eventRole(content, metadata);
    const name = displayName(content, metadata);
    if (role !== null && TOOL_ROLES.has(role)) {
      return {
        ...base,
        type: "tool_call_completed",
        name,
        result,
        duration_ms: durationMs,
      };
    }
    if (role !== null && SUB_AGENT_ROLES.has(role)) {
      return {
        ...base,
        type: "subagent_completed",
        subagent: name,
        result,
        duration_ms: durationMs,
      };
    }
    if (role === "agent") {
      const reasoning = content["reasoning_summary"];
      return {
        ...base,
        type: "final_response",
        agent: optionalString(metadata["display_name"]),
        text: typeof result === "string" ? result : "",
        result,
        reasoning_summary: typeof reasoning === "string" ? reasoning : null,
        metrics,
      };
    }

    if (metadata["content_type"] === "json" && Object.hasOwn(content, "duration")) {
      return {
        ...base,
        type: "tool_call_completed",
        name,
        result,
        duration_ms: durationMs,
      };
    }
    const isRoot =
      base.parent_call_id === null &&
      (base.root_call_id === null || base.root_call_id === base.call_id);
    if (isRoot) {
      const reasoning = content["reasoning_summary"];
      return {
        ...base,
        type: "final_response",
        agent: optionalString(metadata["display_name"]),
        text: typeof result === "string" ? result : "",
        result,
        reasoning_summary: typeof reasoning === "string" ? reasoning : null,
        metrics,
      };
    }
    return raw(payload, wireType);
  }

  if (wireType === "error") {
    const [message, code] = extractError(content);
    const errorContent = isRecord(content) ? content : {};
    const source = optionalString(errorContent["error_source"]);
    return {
      ...base,
      type: "error",
      message,
      code,
      error_source:
        source === "provider" || source === "tool" || source === "auth" || source === "agentflow"
          ? source
          : null,
      error_category: optionalString(errorContent["error_category"]),
      retryable: optionalBoolean(errorContent["retryable"]),
      provider: optionalString(errorContent["provider"]),
      model: optionalString(errorContent["model"]),
      retry_after_seconds: optionalNumber(errorContent["retry_after_seconds"]),
      request_id: optionalString(errorContent["request_id"]),
    };
  }

  if (wireType === "approval_required") {
    if (!isRecord(content)) {
      return raw(payload, wireType);
    }
    const timeout = coerceOptionalFloat(content["timeout"]);
    if (timeout.invalid) {
      return raw(payload, wireType);
    }
    return {
      ...base,
      type: "approval_required",
      approval_id: String(content["id"] ?? ""),
      tool: String(content["tool_name"] ?? ""),
      arguments: isRecord(content["arguments"]) ? content["arguments"] : {},
      timeout: timeout.value,
      conversation_id: optionalString(content["conversation_id"]),
      content,
      metadata,
    };
  }

  if (APPROVAL_RESOLVED_TYPES.has(wireType)) {
    const resolution = wireType.replace("approval_", "") as ApprovalResolution;
    const item = isRecord(content) ? content : {};
    const enrichedContent = { ...item, resolution };
    const enrichedMetadata = { ...metadata, resolution };
    return {
      ...base,
      type: "approval_resolved",
      approval_id: optionalString(item["id"]),
      resolution,
      decision: resolution,
      reason: optionalString(item["reason"]),
      content: enrichedContent,
      metadata: enrichedMetadata,
    };
  }

  if (wireType === "question_required") {
    if (!isRecord(content)) {
      return raw(payload, wireType);
    }
    const timeout = coerceOptionalFloat(content["timeout"]);
    if (timeout.invalid) {
      return raw(payload, wireType);
    }
    const rawQuestions = Array.isArray(content["questions"]) ? content["questions"] : [];
    const questions = rawQuestions.filter(isRecord);
    const firstQuestion = questions[0] ?? {};
    const question =
      content["question"] ??
      content["prompt"] ??
      content["message"] ??
      firstQuestion["prompt"] ??
      "";
    return {
      ...base,
      type: "question_required",
      question_id: String(content["id"] ?? ""),
      question: String(question),
      questions,
      prompt: optionalString(content["prompt"] ?? firstQuestion["prompt"]),
      timeout: timeout.value,
      conversation_id: optionalString(content["conversation_id"]),
      content,
      metadata,
    };
  }

  if (QUESTION_RESOLVED_TYPES.has(wireType)) {
    const item = isRecord(content) ? content : {};
    const resolution =
      wireType === "question_answered" && (item["skipped"] === true || item["status"] === "skipped")
        ? "skipped"
        : (wireType.replace("question_", "") as QuestionResolution);
    const answers = isRecord(item["answers"]) ? item["answers"] : null;
    const enrichedContent = { ...item, resolution };
    const enrichedMetadata = { ...metadata, resolution };
    return {
      ...base,
      type: "question_resolved",
      question_id: optionalString(item["id"]),
      resolution,
      status: resolution,
      answer: Object.hasOwn(item, "answer") ? item["answer"] : answers,
      answers,
      responder: optionalString(item["responder"]),
      reason: optionalString(item["reason"]),
      content: enrichedContent,
      metadata: enrichedMetadata,
    };
  }

  if (wireType === "refinement") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "refinement",
      attempt: optionalNumber(item["reflection_attempt"]),
      max_attempts: optionalNumber(item["reflection_max_attempts"]),
      reason: optionalString(item["reflection_reason"]),
      content: item,
    };
  }

  if (wireType === "stream_accepted" || wireType === "stream_run_started") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: wireType,
      terminal: item["terminal"] === true,
      conversation_id: optionalString(item["conversation_id"]),
      message_id: optionalString(item["message_id"]),
      run_id: optionalString(item["conversation_run_id"] ?? item["run_id"]),
      recovery_stream: optionalString(item["recovery_stream"]),
      content: item,
    };
  }

  if (RUN_CANCELLED_TYPES.has(wireType)) {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "run_cancelled",
      terminal: true,
      terminal_reason: "cancelled",
      conversation_id: optionalString(item["conversation_id"]),
      message_id: optionalString(item["message_id"]),
      run_id: optionalString(item["conversation_run_id"] ?? item["run_id"]),
      recovery_stream: optionalString(item["recovery_stream"]),
      status: "cancelled",
      reason: optionalString(item["reason"] ?? item["message"]),
      content: item,
    };
  }

  if (wireType === "stream_detached") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "stream_detached",
      terminal: item["terminal"] === true,
      reason: optionalString(item["reason"]),
      conversation_id: optionalString(item["conversation_id"]),
      recovery_stream: optionalString(item["recovery_stream"]),
      message: optionalString(item["message"]),
      content: item,
    };
  }

  if (wireType === "stream_recovery") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "stream_recovery",
      terminal: item["terminal"] === true,
      conversation_id: optionalString(item["conversation_id"]),
      message_id: optionalString(item["message_id"]),
      recovery_stream: optionalString(item["recovery_stream"]),
      already_processed: item["already_processed"] === true,
      in_progress: item["in_progress"] === true,
      run_status: optionalString(item["run_status"]),
      message: optionalString(item["message"]),
      assistant_message: optionalString(item["assistant_message"]),
      assistant_part_id: optionalString(item["assistant_part_id"]),
      error: item["error"] ?? null,
      content: item,
    };
  }

  if (wireType === "subscriber_overrun") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "subscriber_overrun",
      terminal: false,
      needs_resync: true,
      content: { ...item, needs_resync: true },
    };
  }

  if (
    wireType === "artifact_started" ||
    wireType === "artifact_completed" ||
    wireType === "artifact_error"
  ) {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: wireType,
      artifact_id: optionalString(item["artifact_id"] ?? item["id"]),
      artifact_type: optionalString(item["artifact_type"] ?? item["type"]),
      status: optionalString(item["status"] ?? item["stream_status"]),
      conversation_id: optionalString(item["conversation_id"]),
      content: item,
    };
  }

  if (wireType === "artifact_progress") {
    return artifactProgress(isRecord(content) ? content : {}, base);
  }

  if (wireType === "artifact_result_delta") {
    const item = isRecord(content) ? content : {};
    return {
      ...base,
      type: "artifact_result_delta",
      artifact_id: optionalString(item["artifact_id"] ?? item["id"]),
      artifact_type: optionalString(item["artifact_type"]),
      conversation_id: optionalString(item["conversation_id"]),
      content: item,
      metadata,
    };
  }

  return raw(payload, wireType);
}

function baseFields(payload: Record<string, unknown>): BaseFields {
  const metadata = isRecord(payload["metadata"]) ? payload["metadata"] : {};
  return {
    call_id: String(payload["call_id"] ?? ""),
    parent_call_id: optionalString(payload["parent_call_id"]),
    root_call_id: optionalString(payload["root_call_id"]),
    seq: optionalNumber(payload["seq"]),
    timestamp: dateOrNull(payload["timestamp"]),
    compare_group_id: optionalString(metadata["compare_group_id"]),
    variant_index: optionalNumber(metadata["variant_index"]),
    raw: payload,
  };
}

function raw(payload: Record<string, unknown>, wireType: string): RawEvent {
  return {
    ...baseFields(payload),
    type: "raw",
    wire_type: wireType,
    content: payload["content"],
    metadata: isRecord(payload["metadata"]) ? payload["metadata"] : {},
  };
}

function eventRole(
  content: Record<string, unknown>,
  metadata: Record<string, unknown>,
): string | null {
  return optionalString(
    metadata["role"] ??
      metadata["call_type"] ??
      metadata["executable_type"] ??
      content["role"] ??
      content["call_type"] ??
      content["executable_type"],
  );
}

function liveDeltaContentType(
  content: Record<string, unknown>,
  metadata: Record<string, unknown>,
): string | null {
  const metadataType = optionalString(metadata["content_type"]);
  if (metadataType !== null && LIVE_DELTA_CONTENT_TYPES.has(metadataType)) {
    return metadataType;
  }
  const payloadType = optionalString(content["type"]);
  if (payloadType !== null && LIVE_DELTA_CONTENT_TYPES.has(payloadType)) {
    return payloadType;
  }
  return null;
}

function artifactProgress(item: Record<string, unknown>, base: BaseFields): ArtifactProgress {
  return {
    ...base,
    type: "artifact_progress",
    artifact_id: optionalString(item["artifact_id"] ?? item["id"]),
    artifact_type: optionalString(item["artifact_type"]),
    progress: optionalNumber(item["progress"]),
    status: optionalString(item["status"] ?? item["stream_status"]),
    conversation_id: optionalString(item["conversation_id"]),
    content: item,
  };
}

function maybeJson(value: unknown): unknown {
  if (typeof value !== "string") {
    return value;
  }
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return value;
  }
}

function coerceDurationMs(value: unknown): number | null {
  const seconds = optionalNumber(value);
  return seconds === null ? null : Math.trunc(seconds * 1000);
}

function extractError(content: unknown): [string, string | null] {
  if (isRecord(content)) {
    const message = content["error_message"] ?? content["message"] ?? "Unknown error";
    return [String(message), optionalString(content["error_type"])];
  }
  return [content ? String(content) : "Unknown error", null];
}

function displayName(content: Record<string, unknown>, metadata: Record<string, unknown>): string {
  return String(content["name"] ?? metadata["display_name"] ?? "");
}

function coerceOptionalFloat(
  value: unknown,
): { invalid: false; value: number | null } | { invalid: true } {
  if (value === null || value === undefined) {
    return { invalid: false, value: null };
  }
  const parsed = optionalNumber(value);
  return parsed === null ? { invalid: true } : { invalid: false, value: parsed };
}
