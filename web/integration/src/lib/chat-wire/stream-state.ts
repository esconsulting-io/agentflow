import type { Event } from "./chat-events.js";

import { isChildCallEvent } from "./call-scope.js";

import { isTerminalExecutionStatus } from "./conversation-data.js";

import { isRecord, optionalNumber, optionalString, type ExtensibleRecord } from "./wire-values.js";

export type StreamFrameSource = "chat";

export type StreamTerminalReason = "completed" | "error" | "cancelled" | "detached" | null;

export interface AgentFlowStreamFrame<
  TEvent = Event,
> extends ExtensibleRecord {
  source: StreamFrameSource;
  type: string;
  event: TEvent;
  conversation_id: string | null;
  message_id: string | null;
  run_id: string | null;
  call_id: string | null;
  root_call_id: string | null;
  last_event_id: string | null;
  cursor: string | null;
  seq: number | null;
  timestamp: Date | null;
  retry: number | null;
  terminal: boolean;
  terminal_reason: StreamTerminalReason;
  needs_resync: boolean;
  dedupe_key: string;
}

export function normalizeChatStreamFrame(event: Event): AgentFlowStreamFrame<Event> {
  const content = isRecord(event["content"]) ? event["content"] : {};
  const raw = isRecord(event.raw) ? event.raw : {};
  const lastEventId = chatStreamEventId(event, raw);
  const messageId =
    optionalString(event["message_id"]) ??
    optionalString(content["message_id"]) ??
    (event.type === "final_response" ? event.call_id : null);
  const runId =
    optionalString(event["run_id"]) ??
    optionalString(content["conversation_run_id"] ?? content["run_id"]);
  const conversationId =
    optionalString(event["conversation_id"]) ?? optionalString(content["conversation_id"]);
  const terminalReason = chatTerminalReason(event, content);
  const key = dedupeKey("chat", event.type, lastEventId, event.seq, messageId, event.call_id);
  const callId = event.call_id || null;
  const rootCallId = explicitRootCallId(event);
  const needsResync = event.type === "subscriber_overrun" || content["needs_resync"] === true;
  return {
    source: "chat",
    type: event.type,
    event,
    conversation_id: conversationId,
    message_id: messageId,
    run_id: runId,
    call_id: callId,
    root_call_id: rootCallId,
    last_event_id: lastEventId,
    cursor: lastEventId,
    seq: event.seq,
    timestamp: event.timestamp,
    retry: optionalNumber(raw["sse_retry"]),
    terminal: terminalReason !== null,
    terminal_reason: terminalReason,
    needs_resync: needsResync,
    dedupe_key: key,
  };
}

function chatStreamEventId(event: Event, raw: Record<string, unknown>): string | null {
  const eventId = optionalString(raw["event_id"]);
  if (eventId !== null) {
    return eventId;
  }
  if (event.type === "stream_accepted" || event.type === "stream_run_started") {
    return null;
  }
  return optionalString(raw["sse_id"]);
}

function explicitRootCallId(event: Event): string | null {
  if (event.root_call_id !== null) {
    return event.root_call_id;
  }
  if (
    event.call_id &&
    isRecord(event.raw) &&
    Object.hasOwn(event.raw, "parent_call_id") &&
    event.parent_call_id === null
  ) {
    return event.call_id;
  }
  return null;
}

function chatTerminalReason(event: Event, content: Record<string, unknown>): StreamTerminalReason {
  if (isChildCallEvent(event)) {
    return null;
  }
  if (event.type === "run_cancelled") {
    return "cancelled";
  }
  if (event.type === "final_response") {
    return completionReason(event);
  }
  if (
    (event.type === "tool_call_completed" || event.type === "subagent_completed") &&
    explicitRootCallId(event) === event.call_id
  ) {
    return completionReason(event);
  }
  if (event.type === "error") {
    return "error";
  }
  if (event.type === "stream_detached") {
    return "detached";
  }
  if (event.type === "stream_recovery") {
    return (
      terminalReasonFromRunStatus(event.run_status) ??
      terminalReasonFromWireType(optionalString(content["type"])) ??
      explicitTerminalReason(content) ??
      (event.in_progress ? "detached" : "completed")
    );
  }
  if (content["terminal"] === true) {
    return (
      terminalReasonFromWireType(optionalString(content["type"])) ??
      explicitTerminalReason(content) ??
      terminalReasonFromRunStatus(optionalString(content["run_status"] ?? content["status"])) ??
      "completed"
    );
  }
  return null;
}

function completionReason(event: Event): StreamTerminalReason {
  const metadata = isRecord(event.raw["metadata"]) ? event.raw["metadata"] : {};
  const outcome = optionalString(metadata["terminal_outcome"]);
  if (
    metadata["execution_status"] === "cancelled" ||
    outcome === "cancelled" ||
    outcome === "user_stopped" ||
    outcome === "blocked"
  )
    return "cancelled";
  const result = isRecord(event["result"]) ? event["result"] : {};
  return outcome === "error" ||
    outcome === "execution_timeout" ||
    metadata["execution_status"] === "failed" ||
    result["success"] === false ||
    result["is_error"] === true ||
    result["isError"] === true
    ? "error"
    : "completed";
}

function terminalReasonFromRunStatus(status: string | null): StreamTerminalReason {
  if (!isTerminalExecutionStatus(status)) {
    return null;
  }
  if (status === "cancelled") {
    return "cancelled";
  }
  return status === "failed" ? "error" : "completed";
}

function terminalReasonFromWireType(wireType: string | null): StreamTerminalReason {
  if (
    wireType === "run_cancelled" ||
    wireType === "stream_run_cancelled" ||
    wireType === "stream_cancelled" ||
    wireType === "cancelled"
  ) {
    return "cancelled";
  }
  return null;
}

function explicitTerminalReason(content: Record<string, unknown>): StreamTerminalReason {
  const reason = optionalString(content["terminal_reason"]);
  if (
    reason === "completed" ||
    reason === "error" ||
    reason === "cancelled" ||
    reason === "detached"
  ) {
    return reason;
  }
  return null;
}

function dedupeKey(
  source: StreamFrameSource,
  type: string,
  eventId: string | null,
  seq: number | null,
  messageId: string | null,
  fallbackId: string | null,
): string {
  if (eventId) return `${source}:sse:${eventId}`;
  if (seq !== null) return `${source}:seq:${seq}`;
  if (messageId) return `${source}:message:${messageId}:${type}`;
  if (fallbackId) return `${source}:id:${fallbackId}:${type}`;
  return `${source}:${type}`;
}
