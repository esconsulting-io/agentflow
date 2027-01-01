import type { SystemEventKind } from '@es-agentflow/acorn-ui-elements';
import { effortLabel } from './agents/reasoning.js';
import type { ChatEntry } from './live-chat.js';
import { withModelLabels } from './model-display.js';

export type ChatCheckpointAction =
  | { kind: 'artifact'; label: string; id: string; artifactType: string }
  | { kind: 'goal'; label: string; conversationId: string }
  | { kind: 'wiki'; label: string; path: string };
export type ChatCheckpoint =
  | { type: 'event'; kind: SystemEventKind; timestamp?: number; action?: ChatCheckpointAction;
      source?: { label: string; href: string }; provider?: string; modelId?: string; rootAgent?: boolean; paused?: boolean; trigger?: string }
  | { type: 'history'; timestamp?: number; count?: number; boundary?: number; summary?: string };

const kinds: Readonly<Record<string, SystemEventKind>> = {
  chat_configuration_changed: 'configuration',
  user_cancellation: 'cancelled',
  goal_completed: 'completed',
  goal_waiting: 'waiting',
  goal_blocked: 'blocked',
  scheduled_sleep: 'sleeping',
  question_answered: 'completed',
};

const goalLabels = {
  waiting: 'Goal is waiting.',
  blocked: 'Goal is blocked.',
  paused: 'Goal is paused.',
} as const;
type VisibleGoalStatus = keyof typeof goalLabels;
const attentionLabels = {
  needs_review: 'Goal is waiting for your review.',
  needs_reply: 'Goal is waiting for your reply.',
  needs_approval: 'Goal is waiting for your approval.',
} as const;

const cancellationCopy = new Map([
  ['User cancelled conversation run', 'Response stopped.'],
  ['User cancelled execution', 'Execution stopped.'],
  ['User cancelled executions for this conversation', 'All executions for this conversation stopped.'],
]);

function record(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function text(value: unknown) {
  return typeof value === 'string' ? value.trim() || undefined : undefined;
}

function exact(value: unknown) {
  return text(value) === value && typeof value === 'string' ? value : undefined;
}

function date(value: unknown) {
  const ms = value instanceof Date ? value.getTime() : typeof value === 'string' ? Date.parse(value) : value;
  return typeof ms === 'number' && Number.isFinite(new Date(ms).getTime()) ? ms : undefined;
}

function count(value: unknown) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : undefined;
}

export function checkpointTime(value: number, now = Date.now()) {
  const instant = new Date(value);
  const elapsed = Math.max(0, now - value);
  const title = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(instant);
  const minutes = Math.floor(elapsed / 60_000);
  const label = minutes < 1 ? 'Just now' : minutes < 60 ? minutes + 'm ago'
    : minutes < 1440 ? Math.floor(minutes / 60) + 'h ago' : title;
  return { label, title, dateTime: instant.toISOString() };
}

const reasoningLabels: Readonly<Record<string, string>> = {
  omitted: 'Default', default: 'Default', disabled: 'Off', none: 'Off', enabled: 'Enabled',
  max: 'Maximum',
};

export function checkpointReasoningLabel(value: string | undefined) {
  return value ? reasoningLabels[value] ?? effortLabel(value) : reasoningLabels.omitted!;
}

export function configurationCheckpointText(
  from: { id: string; name: string; provider?: string; reasoning?: string },
  to: { id: string; name: string; provider?: string; reasoning?: string },
) {
  const parts: string[] = [];
  if (from.id !== to.id) {
    const [before, after] = withModelLabels([from, to].map(model => ({
      model: model.id, label: model.name, provider: model.provider,
    })));
    parts.push(`Model changed from ${before.label} to ${after.label}.`);
  }
  if (from.reasoning !== undefined && to.reasoning !== undefined) {
    const before = effortLabel(from.reasoning);
    const after = effortLabel(to.reasoning);
    if (before !== after) parts.push(`Reasoning changed from ${before} to ${after}.`);
  }
  return parts.join(' ') || undefined;
}

function configCopy(metadata: Record<string, unknown>) {
  const from = text(metadata.chat_change_from);
  const to = text(metadata.chat_change_to);
  const fromId = text(metadata.chat_change_from_id);
  const toId = text(metadata.chat_change_to_id);
  if (!from || !to || !fromId || !toId) return;
  if (metadata.chat_change_kind === 'root_agent') return `Agent changed from ${from} to ${to}.`;
  if (metadata.chat_change_kind !== 'model') return;
  return configurationCheckpointText(
    { id: fromId, name: from, reasoning: text(metadata.chat_change_reasoning_effort_from_display) },
    { id: toId, name: to, reasoning: text(metadata.chat_change_reasoning_effort_to_display) },
  );
}

function internalAction(input: unknown, conversationId: string): ChatCheckpointAction | undefined {
  const value = record(input);
  const label = exact(value.label);
  if (!label) return;
  switch (value.type) {
    case 'open_artifact': {
      const id = exact(value.artifact_id);
      const artifactType = exact(value.artifact_type);
      if (id && artifactType) return { kind: 'artifact', label, id, artifactType };
      break;
    }
    case 'open_conversation_goal':
      if (value.conversation_id === conversationId) return { kind: 'goal', label, conversationId };
      break;
    case 'open_wiki_page': {
      const path = exact(value.path);
      if (path) return { kind: 'wiki', label, path };
    }
  }
}

function externalSource(input: unknown) {
  const value = record(input);
  const href = exact(value.url);
  if (!href || /\s/u.test(href) || [...href].some(char => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127)) return;
  const url = URL.parse(href);
  if (!url || !['https:', 'http:'].includes(url.protocol)) return;
  return { label: exact(value.label) ?? 'Open source', href };
}

export const isChatCheckpoint = (value: Record<string, unknown>) =>
  value.role === 'event' || value.type === 'event';

export function checkpointFromTimeline(value: Record<string, unknown>, conversationId: string): ChatEntry | undefined {
  const id = exact(value.id);
  const metadata = record(value.metadata);
  if (!id || metadata.show_in_timeline === false || metadata.fully_hidden === true || metadata.guardrail_block === true) return;
  const trigger = exact(metadata.trigger_type) ?? (metadata.kind === 'user_cancellation' ? 'user_cancellation' : undefined);
  const label = text(metadata.trigger_display) ?? text(value.content);
  const timestamp = date(value.timestamp);
  if (trigger === 'history_compaction') {
    return {
      id, kind: 'notice', status: 'completed', text: 'History summarized',
      checkpoint: {
        type: 'history', timestamp, count: count(metadata.compacted_count), boundary: count(metadata.covered_until_seq),
        summary: text(metadata.summary_text),
      },
    };
  }
  let display = label ?? 'System event';
  switch (trigger) {
    case 'chat_configuration_changed': display = configCopy(metadata) ?? display; break;
    case 'user_cancellation': {
      const cancellation = text(metadata.trigger_display) ?? (metadata.trigger_type === trigger ? text(value.content) : undefined);
      display = cancellation ? cancellationCopy.get(cancellation) ?? cancellation : 'Stopped by user.';
      break;
    }
    case 'goal_started': display = 'Goal started.'; break;
    case 'goal_progress': display = 'Continuing goal.'; break;
    case 'goal_wake': display = label ?? 'External update received.'; break;
    case 'goal_completed': display = label ? label.replace(/[.!?]$/u, '') + '.' : 'Goal completed.'; break;
    case 'scheduled_sleep': display = label ?? 'Scheduled sleep'; break;
    case 'question_answered': display = label ?? 'Question answered.'; break;
  }
  return {
    id, kind: 'notice', status: 'completed', text: display,
    ...(metadata.chat_change_kind === 'root_agent' && { agentId: exact(metadata.chat_change_to_id) }),
    checkpoint: {
      type: 'event', kind: trigger && Object.hasOwn(kinds, trigger) ? kinds[trigger]! : 'updated', trigger, timestamp,
      action: internalAction(metadata.internal_action, conversationId), source: externalSource(metadata.trigger_link),
      provider: trigger === 'chat_configuration_changed' ? exact(metadata.chat_change_model_provider) : undefined,
      modelId: trigger === 'chat_configuration_changed' && metadata.chat_change_kind === 'model'
        ? exact(metadata.chat_change_model_id) ?? exact(metadata.chat_change_to_id) : undefined,
      rootAgent: trigger === 'chat_configuration_changed' && metadata.chat_change_kind === 'root_agent',
      paused: trigger === 'goal_paused',
    },
  };
}

export function currentGoalCheckpoint(
  id: string | null, status: unknown, attention?: unknown, updatedAt?: unknown,
): ChatEntry | undefined {
  if (!id || typeof status !== 'string' || !Object.hasOwn(goalLabels, status)) return;
  const visible = status as VisibleGoalStatus;
  const label = visible === 'waiting' && typeof attention === 'string' && Object.hasOwn(attentionLabels, attention)
    ? attentionLabels[attention as keyof typeof attentionLabels] : goalLabels[visible];
  return {
    id: 'goal-status-' + id, kind: 'notice', status: 'completed', text: label,
    checkpoint: {
      type: 'event', kind: visible === 'paused' ? 'updated' : visible, trigger: 'goal_' + visible,
      timestamp: date(updatedAt), paused: visible === 'paused',
    },
  };
}
