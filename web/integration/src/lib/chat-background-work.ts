import type { BackgroundSubAgentTaskProjection as BackgroundSubAgentTask } from '@es-agentflow/sdk';
import type { ChatEntry, ChatTurnItem, LiveChatConversation } from './live-chat.js';

export type ChatBackgroundStop = 'sending' | 'requested' | 'cancelled' | 'failed';
export const backgroundReadError = 'Couldn’t update subagent activity.';

const tasksByToolCall = new WeakMap<readonly BackgroundSubAgentTask[], Map<string, BackgroundSubAgentTask[]>>();

export function backgroundTaskFor(entry: ChatEntry, tasks: readonly BackgroundSubAgentTask[] = []) {
  if (!tasks.length) return undefined;
  let index = tasksByToolCall.get(tasks);
  if (!index) {
    index = new Map<string, BackgroundSubAgentTask[]>();
    for (const task of tasks) {
      if (!task.tool_call_id) continue;
      const list = index.get(task.tool_call_id);
      if (list) list.push(task);
      else index.set(task.tool_call_id, [task]);
    }
    tasksByToolCall.set(tasks, index);
  }
  const bucket = index.get(entry.callId ?? entry.id);
  if (!bucket) return undefined;
  const matches = entry.rootCallId ? bucket.filter(task => task.root_call_id === entry.rootCallId) : bucket;
  return matches.length === 1 ? matches[0] : undefined;
}

export function backgroundActivity(conversation: LiveChatConversation, entry: ChatEntry) {
  if (entry.kind !== 'agent') return;
  const task = backgroundTaskFor(entry, conversation.backgroundTasks);
  if (!entry.background && !task) return;
  const stop = conversation.backgroundStops?.get(entry.id);
  const status = task?.raw_status;
  const terminal = status === 'completed' || status === 'failed' || status === 'cancelled';
  const outcome = terminal ? status : stop === 'cancelled' ? 'cancelled' : task ? 'pending' : entry.status;
  const state = outcome === 'cancelled' ? 'stopped' : outcome !== 'pending' ? 'settled'
    : stop === 'sending' || stop === 'requested' ? 'cancel-requested'
      : stop === 'failed' ? 'cancel-failed' : status === 'queued' || !task && entry.background === 'queued' ? 'queued' : 'running';
  const blocker = outcome === 'pending' && state !== 'cancel-requested' ? task?.blocked_on?.kind : undefined;
  const waiting = blocker === 'approval' ? 'Waiting for approval'
    : blocker === 'parent_reply' ? 'Waiting for parent' : undefined;
  const canCancel = Boolean((status === 'queued' || status === 'processing' || status === 'running') && conversation.canSend &&
    conversation.canStopBackground && !conversation.stopping && !conversation.loading && !conversation.revalidating &&
    !conversation.error && outcome === 'pending' && state !== 'cancel-requested');
  return { outcome, state, blocker, waiting, canCancel } as const;
}

export function delegationAssignment(input: string | undefined): string {
  if (!input) return '';
  try {
    const args: unknown = JSON.parse(input);
    if (args && typeof args === 'object' && 'message' in args && typeof args.message === 'string') return args.message;
  } catch {
    return input;
  }
  return input;
}

export function delegationExchange(
  event: Record<string, unknown>,
  metadata: Record<string, unknown>,
  owner: ChatEntry,
  order: number,
): Extract<ChatTurnItem, { kind: 'exchange' }> | undefined {
  const childMessage = metadata.message_kind === 'child_agent_message' && event.type === 'delta';
  const parentMessage = event.type === 'message' && (metadata.message_kind === 'parent_agent_message' ||
    event.role === 'injected_user' && metadata.injected === true && metadata.message_kind === undefined);
  if ((!childMessage && !parentMessage) || typeof event.content !== 'string' || !event.content.trim()) return;
  const name = childMessage ? metadata.sub_agent_name : metadata.source_agent_name;
  return {
    kind: 'exchange',
    id: owner.id + ':exchange:' + (event.seq ?? order),
    direction: childMessage ? 'received' : 'sent',
    author: typeof name === 'string' && name.trim() ? name : childMessage ? owner.name ?? 'Subagent' : 'Parent agent',
    text: event.content,
    awaitingReply: metadata.message_mode === 'send_and_wait',
  };
}
