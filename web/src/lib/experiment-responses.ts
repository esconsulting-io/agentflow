import type { AgentLabTimelineEvent, AgentLabTimelineMessage, AgentLabTraceResponse } from "./responses/evaluations.ts";

export type ResponseFeedback = "thumbs_up" | "thumbs_down" | null;

export interface ExperimentResponseTarget {
  turnId: string;
  slotId: string;
  conversationId: string;
  messageId: string;
}
export interface ExperimentPromotionDraft { name: string; description: string }
export interface ExperimentPromotedAgent { id: string; name: string; parentId: string }
export interface ExperimentTraceStep {
  id: string;
  parentId: string | null;
  label: string;
  operation: string;
  offsetMs: number | null;
  durationMs: number | null;
  status: string | null;
  input: unknown;
  output: unknown;
  error: unknown;
}
export interface ExperimentTrace {
  steps: ExperimentTraceStep[];
  durationMs: number;
  recordedScope: string;
}
export interface ExperimentTraceDebug {
  callId: string;
  model: string | null;
  inputTokens: number | null;
  outputTokens: number | null;
  durationMs: number | null;
  phaseCount: number;
}

export const responseIdentity = (target: ExperimentResponseTarget) =>
  JSON.stringify([target.turnId, target.slotId, target.conversationId, target.messageId]);

export function feedbackValue(value: unknown): ResponseFeedback {
  return value === "thumbs_up" || value === "thumbs_down" ? value : null;
}

export function savedResponseAssistant(messages: readonly Record<string, unknown>[], messageId: string) {
  const requestIndex = messages.findIndex(message => message.role === "user" && message.id === messageId);
  if (requestIndex < 0) return;
  let assistant: Record<string, unknown> | undefined;
  for (const message of messages.slice(requestIndex + 1)) {
    if (message.role === "user") break;
    if (message.role === "assistant" && typeof message.id === "string" && message.id &&
        (message.request_user_part_id == null || message.request_user_part_id === "" || message.request_user_part_id === messageId)) {
      assistant = message;
    }
  }
  return assistant;
}

function responseEvents(assistant: AgentLabTimelineMessage): AgentLabTimelineEvent[] {
  const root = assistant.metadata.root_call_id;
  const knownRoots = new Set(assistant.unifiedEvents.map(event => event.root_call_id));
  if (typeof root !== "string" && knownRoots.size !== 1) return [];
  const events = assistant.unifiedEvents.filter(event => typeof root !== "string" || event.root_call_id === root);
  return [...events].sort((a, b) => a.seq - b.seq);
}
function eventLabel(event: AgentLabTimelineEvent) {
  return event.metadata.label || event.display_config?.title || event.call_name ||
    event.metadata.phase_name || event.call_type || "Execution step";
}

export function responseTrace(assistant: AgentLabTimelineMessage, recordedScope: string): ExperimentTrace {
  const events = responseEvents(assistant);
  const groups = new Map<string, AgentLabTimelineEvent[]>();
  for (const event of events) {
    if (!event.call_id || event.type === "delta" || event.type === "refinement") continue;
    const key = event.metadata.trace_phase && event.metadata.phase_name
      ? `${event.call_id}:phase:${event.metadata.phase_name}` : event.call_id;
    const previous = groups.get(key) ?? [];
    previous.push(event);
    groups.set(key, previous);
  }
  const times = events.flatMap(event => event.timestamp ? [event.timestamp.getTime()] : []);
  const origin = times.length ? Math.min(...times) : null;
  const steps = [...groups].map(([id, items]): ExperimentTraceStep => {
    const first = items[0], last = items.at(-1)!;
    const start = items.find(event => event.type === "start") ?? first;
    const end = items.filter(event => event.type === "end" || event.type === "error").at(-1);
    const duration = end?.display_config?.duration_ms ?? (start.timestamp && end?.timestamp
      ? Math.max(0, end.timestamp.getTime() - start.timestamp.getTime()) : null);
    return {
      id, parentId: id.includes(":phase:") ? first.call_id : first.parent_call_id,
      label: eventLabel(first), operation: first.metadata.phase_name || first.call_type || first.type,
      offsetMs: start.timestamp && origin !== null ? start.timestamp.getTime() - origin : null,
      durationMs: duration, status: end?.metadata.terminal_outcome || end?.metadata.execution_status || end?.type ||
        last.metadata.execution_status || null,
      input: start.type === "start" ? start.content : null,
      output: end?.type === "end" ? end.content : null,
      error: end?.type === "error" ? end.content : null,
    };
  });
  const durationMs = steps.reduce((max, step) => Math.max(max, (step.offsetMs ?? 0) + (step.durationMs ?? 0)), 0);
  return { steps, durationMs, recordedScope };
}

export function responseTraceDebug(trace: AgentLabTraceResponse, assistant: AgentLabTimelineMessage): ExperimentTraceDebug[] {
  const ids = new Set(responseEvents(assistant).map(event => event.call_id));
  if (typeof assistant.metadata.root_call_id === "string") ids.add(assistant.metadata.root_call_id);
  return trace.calls.flatMap(call => call.call_id && ids.has(call.call_id) ? [{
    callId: call.call_id, model: call.usage?.model_name ?? null, inputTokens: call.usage?.input_tokens ?? null,
    outputTokens: call.usage?.output_tokens ?? null, durationMs: call.usage?.duration_ms ?? null,
    phaseCount: call.phase_timings.length,
  }] : []);
}
