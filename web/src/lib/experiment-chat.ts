import type { Event as ChatEvent } from "./responses/events.ts";
import { chatObject } from "./chat-configuration.ts";
import type { RecordedChatConversation } from "./live-chat-workspace-view.ts";
import type { ChatEntry, ChatTurnItem } from "./live-chat.ts";
import { projectExperimentTimeline } from "./sdk-chat-repository.ts";
import type { Lane } from "./agent-lab.ts";

function orderedEntries(message: Record<string, unknown>, conversationId: string, showReasoning: boolean) {
  try { return projectExperimentTimeline(message, conversationId, showReasoning); }
  catch { return undefined; }
}

export function savedExperimentChat(
  assistant: Record<string, unknown>, conversationId: string, content: string, status: string | null, showReasoning: boolean,
) {
  const metadata = chatObject(assistant.metadata);
  const events = (Array.isArray(assistant.unifiedEvents) ? assistant.unifiedEvents : []).flatMap(value => {
    const event = chatObject(value);
    return event && typeof event.root_call_id === "string" && typeof event.seq === "number"
      ? [{ ...event, root_call_id: event.root_call_id, seq: event.seq }] : [];
  });
  const rootId = typeof metadata?.root_call_id === "string" ? metadata.root_call_id :
    new Set(events.map(event => event.root_call_id)).size === 1 ? events[0]?.root_call_id : undefined;
  const reasoning = showReasoning && typeof assistant.reasoningSummary === "string" ? assistant.reasoningSummary : undefined;
  const chat = orderedEntries({
    ...assistant, content, conversation_id: assistant.conversation_id ?? conversationId, status: chatStatus(status),
    metadata: { ...metadata, root_call_id: rootId },
    unifiedEvents: rootId ? events.filter(event => event.root_call_id === rootId).sort((a, b) => a.seq - b.seq) : [],
  }, conversationId, showReasoning);
  return { chat, reasoning };
}

export function chatStatus(status?: string | null): ChatEntry["status"] {
  if (status?.startsWith("failed")) return "failed";
  if (status?.startsWith("cancelled")) return "cancelled";
  return status && ["queued", "pending", "running", "streaming", "dispatch_pending", "waiting_for_user"].includes(status) ? "pending" : "completed";
}

function scopeExperimentTurn(entries: readonly ChatEntry[], promptId: string, lane: Lane): ChatEntry[] {
  const scope = (id: string) => JSON.stringify([promptId, id]);
  return entries.map(entry => ({
    ...entry,
    id: scope(entry.id),
    viewId: entry.viewId && scope(entry.viewId),
    callId: entry.callId && scope(entry.callId),
    parentId: entry.parentId && scope(entry.parentId),
    rootCallId: entry.rootCallId && scope(entry.rootCallId),
    ...(entry.kind === "assistant" && { name: entry.name || lane.name, agentId: entry.agentId || lane.slotId || lane.name }),
    comparison: entry.comparison && { ...entry.comparison, groupId: scope(entry.comparison.groupId) },
    timeline: entry.timeline?.map(item => {
      if (item.kind === "call") return { ...item, callId: scope(item.callId) };
      if (item.kind === "interaction") return { ...item, id: scope(item.id) };
      if (item.kind === "checkpoint") return { ...item, entry: { ...item.entry, id: scope(item.entry.id) } };
      return item;
    }),
  }));
}

export function experimentChatConversation(lane: Lane, prompt?: { id: string; text: string }): RecordedChatConversation {
  const id = lane.messageId ?? (prompt && prompt.id + ':response') ?? lane.slotId ?? lane.name;
  const status = !lane.status && lane.error ? "failed" : chatStatus(lane.status);
  const reasoning = lane.reasoning?.trim();
  const sources: ChatEntry[] = lane.chat?.length ? lane.chat : [{
    id, kind: "assistant" as const, text: lane.content, status, error: lane.error,
  }];
  const replies = sources.map(entry => {
    if (entry.kind !== "assistant") return entry;
    const timeline: readonly ChatTurnItem[] = entry.timeline?.length ? entry.timeline : entry.text ? [{ kind: "text", text: entry.text }] : [];
    if (reasoning && !timeline.some(item => item.kind === "reasoning" && item.text.trim())) {
      return { ...entry, timeline: [{ kind: "reasoning" as const, id: entry.id + ":summary", text: reasoning }, ...timeline] };
    }
    return timeline.length ? { ...entry, timeline } : entry;
  });
  const entries: ChatEntry[] = prompt
    ? [{ ...prompt, kind: "user", status: "completed" }, ...scopeExperimentTurn(replies, prompt.id, lane)]
    : replies;
  return { id, title: lane.name, agentId: lane.slotId ?? lane.name, agentName: lane.name, entries, active: status === "pending" };
}

export function createExperimentChatStream(conversationId: string, messageId: string, showReasoning: boolean) {
  const events: Record<string, unknown>[] = [];
  const artifacts = new Map<string, { artifact_id: string; artifact_type: string; title?: string }>();
  let rootId: string | undefined;
  let content = "";
  let reasoningSummary: string | undefined;
  let status: ChatEntry["status"] = "pending";

  function accept(event: ChatEvent): boolean {
    if (event.raw.conversation_id && event.raw.conversation_id !== conversationId ||
        "conversation_id" in event && event.conversation_id && event.conversation_id !== conversationId) return false;
    const incomingRoot = event.root_call_id || (!event.parent_call_id && event.call_id) || undefined;
    if (incomingRoot && rootId && incomingRoot !== rootId) return false;
    rootId ??= incomingRoot;
    const callId = event.call_id || rootId || messageId;
    const common = { ...event.raw, call_id: callId, parent_call_id: event.parent_call_id, root_call_id: rootId ?? messageId };
    const metadata = chatObject(event.raw.metadata) ?? {};
    if (event.type === "final_response" || event.raw.type === "final_response") {
      if (event.parent_call_id) return false;
      const text = event.type === "final_response" ? event.text : event.raw.content;
      if (typeof text === "string") content = text;
      if (event.type === "final_response" && showReasoning) reasoningSummary = event.reasoning_summary ?? undefined;
      status = "completed";
      return true;
    }
    if (event.type === "text_delta" || event.type === "reasoning_delta") {
      const reasoning = event.type === "reasoning_delta" || metadata.content_type === "reasoning" || event.raw.content_type === "reasoning";
      if (reasoning && !showReasoning) return false;
      if (!event.parent_call_id && !reasoning && metadata.show_in_timeline !== false &&
          chatObject(event.raw.display_config)?.show_in_timeline !== false) content += event.text;
      events.push({ ...common, type: "delta", content: event.text, metadata: reasoning ? { ...metadata, content_type: "reasoning" } : metadata });
      return true;
    }
    if (event.type === "artifact_progress" || event.type === "artifact_result_delta" || event.type === "artifact_started" || event.type === "artifact_completed") {
      if (event.artifact_id && event.artifact_type && metadata.show_in_timeline !== false &&
          chatObject(event.raw.display_config)?.show_in_timeline !== false) {
        const title = chatObject(event.content.preview)?.title ?? chatObject(event.content.content)?.title ?? event.content.title;
        const previous = artifacts.get(event.artifact_id);
        artifacts.set(event.artifact_id, { artifact_id: event.artifact_id, artifact_type: event.artifact_type,
          title: typeof title === "string" ? title : previous?.title });
        events.push(common);
        return true;
      }
      return false;
    }
    if (event.raw.type === "start" || event.raw.type === "end" || event.raw.type === "error" ||
        event.type === "tool_progress" || event.type === "tool_result_delta" ||
        event.type.startsWith("approval_") || event.type.startsWith("question_")) {
      events.push(common);
      return true;
    }
    return false;
  }

  return {
    accept,
    snapshot() {
      return {
        content,
        reasoning: reasoningSummary,
        chat: orderedEntries({
          id: messageId + ":response", conversation_id: conversationId, role: "assistant", content, status,
          metadata: { root_call_id: rootId ?? messageId }, unifiedEvents: events, artifact_refs: [...artifacts.values()],
        }, conversationId, showReasoning),
      };
    },
  };
}
