import { parseConversationInfo, parseConversationTimeline } from "./responses/conversations.ts";
import type { ConversationCreationScopeAttribution, ConversationInfo } from "./responses/conversations.ts";
import { explorerIdentifier, type ExplorerFeedback, type ExplorerFilters, type ExplorerSort } from "./admin-explorer-route.ts";

export interface ExplorerTopic { id: string; name: string; active: boolean }
export interface ExplorerRow {
  id: string;
  title: string;
  ownerId: string | null;
  owner: string;
  agentId: string | null;
  agent: string;
  created: string | null;
  updated: string | null;
  scope: ConversationCreationScopeAttribution;
  feedback: ExplorerFeedback[];
}

export function explorerSourceScope(attribution: ConversationCreationScopeAttribution | undefined): string {
  if (attribution?.status !== "recorded") return "Creation scope unknown";
  const scopes = attribution.path.filter(segment => segment.scope_type !== "tenant");
  if (!scopes.length) return "Tenant level";
  return scopes.map(segment => segment.display_name?.trim() || "Scope name unavailable").join(" / ");
}
interface ExplorerEvent {
  name: string | null; type: string; callId: string | null; parentId: string | null; timestamp: string | null;
  model: string | null; error: string | null;
}
export interface ExplorerTraceStep {
  id: string; name: string; outcome: string; parent: string | null; start: string | null; end: string | null;
  duration: number | null; model: string | null; error: string | null;
}
export interface ExplorerMessage {
  id: string;
  role: "user" | "assistant" | "tool";
  status?: "pending" | "completed" | "cancelled" | "failed";
  text: string;
  feedback: ExplorerFeedback | null;
  partId: string | null;
  requestPartId: string | null;
  trace: ExplorerTraceStep[];
  contextCallId: string | null;
  contextTokens: number | null;
}
export interface ExplorerDetail { row: ExplorerRow; messages: ExplorerMessage[] }
export interface ExplorerInfo {
  ownerId: string | null;
  cost: string;
  messages: number;
  toolCalls: number;
  artifacts: number;
  duration: number;
}
export interface ExplorerContext {
  tokens: number | null;
  categories: { id: string; label: string; tokens: number; items: { id: string; label: string; content: string }[] }[];
}
export type ExplorerPosition = { cursor: string } | { offset: number } | { preview: number };
export interface ExplorerList { rows: ExplorerRow[]; total: number | null; next: ExplorerPosition | null }
export interface ExplorerAuthority {
  topics: ExplorerTopic[] | null;
  agentNames: ReadonlyMap<string, string>;
  previewOwners?: ReadonlyMap<string, string>;
}
export interface ExplorerRepository {
  readonly mode: "live" | "demo";
  authorize(signal: AbortSignal): Promise<ExplorerAuthority>;
  list(filters: ExplorerFilters, position: ExplorerPosition | null, signal: AbortSignal, preview?: { query: string; sort: ExplorerSort | null; direction: "asc" | "desc" }): Promise<ExplorerList>;
  detail(id: string, signal: AbortSignal): Promise<ExplorerDetail>;
  assignments?(ids: string[], signal: AbortSignal): Promise<ReadonlyMap<string, ExplorerTopic[]>>;
  info?(id: string, signal: AbortSignal): Promise<ExplorerInfo>;
  context?(id: string, callId: string, signal: AbortSignal): Promise<ExplorerContext>;
  retire?(): void;
}

export class ExplorerAccessError extends Error {}
export class ExplorerUnavailableError extends Error {}

export const explorerObject = (value: unknown): Record<string, unknown> => {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid conversation response.");
  return value as Record<string, unknown>;
};
function maybeObject(value: unknown) {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}
function label(value: unknown) {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}
function nonnegative(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}
function timestamp(value: unknown) {
  if (typeof value !== "string" && typeof value !== "number") return null;
  const date = new Date(value);
  return Number.isFinite(date.valueOf()) ? date.toISOString() : null;
}

function checkTenant(record: Record<string, unknown>, tenant: string) {
  if (record.tenant_name != null && record.tenant_name !== tenant) throw new ExplorerUnavailableError();
}

function toRow(info: ConversationInfo, tenant: string): ExplorerRow {
  checkTenant(info, tenant);
  if (!explorerIdentifier(info.id)) throw new Error("Invalid conversation identity.");
  const owner = maybeObject(info.owner);
  return {
    id: info.id, title: info.title ?? "Untitled conversation", ownerId: info.owner_user_id,
    owner: label(maybeObject(info.owner_principal).display_name) ?? (owner.id === info.owner_user_id ? label(owner.name) : null) ??
      (info.owner_user_id ? "Unknown owner" : "No recorded owner"),
    agentId: info.agent_id, agent: label(info.agent_display_name) ?? (info.agent_id ? "Unknown agent" : "No recorded agent"),
    created: info.created_at?.toISOString() ?? null, updated: info.updated_at?.toISOString() ?? null,
    scope: info.creation_scope,
    feedback: [
      ...(info.feedback_summary?.positive ? ["positive" as const] : []),
      ...(info.feedback_summary?.negative ? ["negative" as const] : []),
    ],
  };
}

export function parseExplorerList(value: unknown, tenant: string, position: ExplorerPosition | null): ExplorerList {
  const page = explorerObject(value);
  if (!Array.isArray(page.conversations) || typeof page.has_more !== "boolean") throw new Error("Invalid conversation page.");
  const rows = page.conversations.map(item => toRow(parseConversationInfo(item), tenant));
  if (new Set(rows.map(row => row.id)).size !== rows.length || page.has_more && !rows.length) throw new Error("Invalid conversation page.");
  if ("next_cursor" in page) {
    if (position && !("cursor" in position) ||
      page.has_more && (typeof page.next_cursor !== "string" || !page.next_cursor.trim() || page.next_cursor !== page.next_cursor.trim()) ||
      !page.has_more && page.next_cursor !== null ||
      position && "cursor" in position && page.next_cursor === position.cursor) throw new Error("Invalid conversation cursor.");
    return { rows, total: null, next: typeof page.next_cursor === "string" ? { cursor: page.next_cursor } : null };
  }
  const { offset, limit, total, has_more } = page;
  const requestedOffset = position && "offset" in position ? position.offset : 0;
  if (position && !("offset" in position) || !nonnegative(offset) || !nonnegative(limit) ||
    !nonnegative(total) || limit < 1 || offset !== requestedOffset || rows.length > limit ||
    has_more !== (offset + rows.length < total)) throw new Error("Invalid conversation offset.");
  return { rows, total, next: has_more ? { offset: offset + rows.length } : null };
}

function eventSummary(value: unknown): ExplorerEvent | null {
  const raw = maybeObject(value), meta = maybeObject(raw.metadata);
  const type = label(raw.type);
  if (!type || /reasoning|token|delta/i.test(type)) return null;
  return {
    name: label(meta.name) ?? label(meta.display_name) ?? label(meta.tool_name) ?? label(meta.agent_name) ?? label(raw.name),
    type, callId: label(raw.call_id), parentId: label(raw.parent_call_id), timestamp: timestamp(raw.timestamp),
    model: label(meta.model), error: type === "error" ? label(meta.error_message) ?? label(raw.content) : null,
  };
}

function traceSteps(events: ExplorerEvent[]): ExplorerTraceStep[] {
  const calls = new Map<string, { start?: ExplorerEvent; end?: ExplorerEvent }>();
  events.forEach((event, index) => {
    const first = event.type === "start" || event.type.endsWith("_start");
    const last = ["end", "error", "cancelled"].includes(event.type) || event.type.endsWith("_end");
    if (!first && !last) return;
    const id = event.callId ?? "event-" + index;
    const call = calls.get(id) ?? {};
    if (first) call.start ??= event;
    else call.end = event;
    calls.set(id, call);
  });
  return Array.from(calls, ([id, call]) => {
    const start = call.start?.timestamp ?? null, end = call.end?.timestamp ?? null;
    const parentId = call.start?.parentId ?? call.end?.parentId;
    const parent = parentId ? calls.get(parentId) : null;
    const name = call.start?.name ?? call.end?.name ?? "Execution step";
    return {
      id, name, start, end, parent: parent?.start?.name ?? parent?.end?.name ?? null,
      outcome: !call.end ? "In progress" : call.end.type === "error" ? "Failed" : call.end.type === "cancelled" ? "Cancelled" : "Completed",
      duration: start && end ? Math.max(0, Date.parse(end) - Date.parse(start)) : null,
      model: call.end?.model ?? call.start?.model ?? null, error: call.end?.error ?? null,
    };
  });
}

function message(value: Record<string, unknown>): ExplorerMessage[] {
  const { id, role } = value;
  if (role !== "user" && role !== "assistant" && role !== "tool") return [];
  if (!explorerIdentifier(id)) throw new Error("Invalid conversation message.");
  const metadata = maybeObject(value.metadata);
  const context = maybeObject(metadata.context_usage);
  const events = Array.isArray(value.unifiedEvents) ? value.unifiedEvents.map(eventSummary).filter(event => event !== null) : [];
  const error = metadata.is_error === true || events.some(event => !event.parentId && (event.type === "error" || event.type === "cancelled"));
  const states = [value.status, metadata.status, metadata.stream_state];
  const cancelled = states.includes("cancelled") || states.includes("cancelled_partial") || events.some(event => !event.parentId && event.type === "cancelled");
  const failed = error || ["failed", "error", "failed_partial"].some(state => states.includes(state));
  const pending = ["queued", "running", "in_progress", "streaming"].some(state => states.includes(state));
  const status = cancelled ? "cancelled" : failed ? "failed" : pending ? "pending" : "completed";
  const feedbackPart = "feedback_part_id" in value ? value.feedback_part_id : id;
  const persisted = explorerIdentifier(feedbackPart) && !feedbackPart.startsWith("assistant_") && value.feedback_enabled !== false;
  const isAssistant = role === "assistant";
  const root = events.find(event => !event.parentId && ["end", "error"].includes(event.type))?.callId;
  const call = metadata.root_call_id ?? root;

  return [{
    id, role, status,
    text: typeof value.content === "string" && value.content ? value.content : (error ? "This response failed." : ""),
    feedback: value.feedback === "thumbs_up" ? "positive" : value.feedback === "thumbs_down" ? "negative" : null,
    partId: isAssistant && status === "completed" && persisted ? feedbackPart : null,
    requestPartId: explorerIdentifier(value.request_user_part_id) ? value.request_user_part_id : null,
    trace: metadata.debug_capture === true ? traceSteps(events) : [],
    contextCallId: metadata.debug_capture === true && context.detail_available === true && explorerIdentifier(call) ? call : null,
    contextTokens: metadata.debug_capture === true && nonnegative(context.input_tokens) ? context.input_tokens : null,
  }];
}

export function parseExplorerDetail(value: unknown, id: string, tenant: string): ExplorerDetail {
  const timeline = parseConversationTimeline(value);
  const row = toRow(timeline.conversation, tenant);
  if (row.id !== id) throw new ExplorerUnavailableError();
  if (timeline.messages.some(item => item.conversation_id != null && item.conversation_id !== id)) throw new ExplorerUnavailableError();
  const messages = timeline.messages.flatMap(message);
  const requests = new Set(messages.filter(item => item.role === "user").map(item => item.id));
  return {
    row,
    messages: messages.map(item => item.requestPartId && !requests.has(item.requestPartId) ? { ...item, requestPartId: null } : item),
  };
}

export function parseExplorerInfo(value: unknown, id: string, tenant: string): ExplorerInfo {
  const record = explorerObject(value);
  checkTenant(record, tenant);
  const { conversation_id, owner_user_id, total_cost_usd, message_count, tool_call_count, artifact_count, duration_seconds } = record;
  if (conversation_id !== id || typeof total_cost_usd !== "string" || !/^\d+(\.\d+)?$/.test(total_cost_usd) ||
    !nonnegative(message_count) || !nonnegative(tool_call_count) || !nonnegative(artifact_count) ||
    typeof duration_seconds !== "number" || !Number.isFinite(duration_seconds) || duration_seconds < 0) throw new ExplorerUnavailableError();
  return { ownerId: label(owner_user_id), cost: total_cost_usd, messages: message_count, toolCalls: tool_call_count, artifacts: artifact_count, duration: duration_seconds };
}

export function parseExplorerContext(value: unknown, id: string, callId: string, tenant: string): ExplorerContext {
  const record = explorerObject(value);
  checkTenant(record, tenant);
  if (record.conversation_id !== id || record.call_id !== callId) throw new ExplorerUnavailableError();
  const detail = explorerObject(record.detail);
  if (!Array.isArray(detail.categories)) throw new ExplorerUnavailableError();
  const categories = detail.categories.map(value => {
    const { id, label: name, tokens, items } = explorerObject(value);
    if (!explorerIdentifier(id) || typeof name !== "string" || !nonnegative(tokens) || !Array.isArray(items)) throw new ExplorerUnavailableError();
    return { id, label: name, tokens, items: items.map(value => {
      const { id, label: name, content } = explorerObject(value);
      if (!explorerIdentifier(id) || typeof name !== "string" || typeof content !== "string") throw new ExplorerUnavailableError();
      return { id, label: name, content };
    }) };
  });
  return { tokens: nonnegative(detail.input_tokens) ? detail.input_tokens : null, categories };
}

export function parseExplorerTopics(value: unknown): ExplorerTopic[] {
  if (!Array.isArray(value)) throw new Error("Invalid conversation topics.");
  return value.map(item => {
    const { id, name, active } = explorerObject(item);
    if (!explorerIdentifier(id, 100) || typeof name !== "string" || !name.trim() || typeof active !== "boolean") throw new Error("Invalid conversation topic.");
    return { id, name, active };
  });
}
