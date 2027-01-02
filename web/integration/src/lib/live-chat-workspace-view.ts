import { artifactLoadingShape } from './chat-artifact-data.js';
import { modelProviderIconSource, tablerIconSource } from '@es-agentflow/acorn-ui-elements';
import type { IconSource, RendererJson } from '@es-agentflow/acorn-ui-core';
import type { InlineTrend, ChatTimelineEntry, ChatWorkspaceArtifact, ChatWorkspaceConversation, ExchangeRecord, MapArtifactContent, ModelPickerOption, StructuredContentBlock, ToolCallReaderValue } from '@es-agentflow/acorn-ui-elements';
import { artifactAuthoringText, assistantResponseBlocks } from './chat-artifact-presentation.js';
import { redactToolInput } from './chat-approval-review.js';
import { chatMapGeography } from './chat-map-geography.js';
import { activityProgressLabel, createChatStatusPicker, mainAgentLiveStatus, subAgentLiveStatus } from './chat-work-status.js';
import { selectChatReader } from './chat-reader.js';
import { projectNativeArtifact } from './chat-native-artifact.js';
import { artifactLabel, artifactReadError, retryRead } from './read-recovery.js';
import { projectPreparedArtifact, reportArtifactHost } from './chat-prepared-artifact.js';
import { checkpointTime, type ChatCheckpointAction } from './chat-checkpoints.js';
import { chatArtifactIcon } from './icons.js';
import { withModelLabels } from './model-display.js';
import { artifactAttention } from './chat-attention.js';
import { backgroundActivity, backgroundReadError, delegationAssignment } from './chat-background-work.js';
import { canChangeChatHistory, canSubmitChatDraft, chatProcessing, responsePrompt, type ChatArtifact, type ChatArtifactRef, type ChatArtifactSelection, type ChatEntry, type ChatLayout, type ChatTurnItem, type LiveChatConversation } from './live-chat.js';

interface MessageActions {
  readonly feedback: boolean;
  readonly delete: boolean;
  readonly canReplay: boolean;
  readonly models?: readonly ModelPickerOption[];
  readonly modelCatalog?: readonly ModelPickerOption[];
  readonly defaultModelId?: string;
  readonly testInAgentLab?: boolean;
  readonly openConversationReferences?: boolean;
  readonly resolveMentions?: boolean;
  readonly attachments?: (entry: ChatEntry) => NonNullable<Extract<ChatTimelineEntry, { kind: 'user-message-item' }>['value']['attachments']> | undefined;
  readonly savedFiles?: readonly ChatTimelineEntry[];
}

const relativeTime = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto', style: 'short' });
const exactTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });

function messageTimestamp(dateTime?: string) {
  if (!dateTime) return;
  const date = new Date(dateTime);
  const minutes = Math.round((date.getTime() - Date.now()) / 60_000);
  const label = Math.abs(minutes) < 1 ? 'Just now'
    : Math.abs(minutes) < 60 ? relativeTime.format(minutes, 'minute')
    : Math.abs(minutes) < 1440 ? relativeTime.format(Math.round(minutes / 60), 'hour')
    : relativeTime.format(Math.round(minutes / 1440), 'day');
  return { label, title: exactTime.format(date), dateTime };
}

export const responseActionId = (entry: ChatEntry) => entry.id + ':actions';

interface InlineMediaAccess {
  readonly project?: (selection: ChatArtifactSelection, canWrite: boolean, slot: string) => ChatWorkspaceArtifact | undefined;
  readonly active: boolean;
  readonly read: (id: string, signal: AbortSignal) => Promise<ChatArtifact>;
}

function resultBlocks(text: string, streaming = false, openReferences = false): readonly StructuredContentBlock[] {
  if (/^\s*(?:\{|\[)/.test(text)) {
    try {
      const formatted = JSON.stringify(JSON.parse(text), null, 2);

      const content = formatted.replace(/\s+/g, '') === text.replace(/\s+/g, '') ? formatted : text;
      return [{ id: 'response', state: 'ready', content: { type: 'code', data: { content, language: 'json' } } }];
    } catch (error) {

      if (!(error instanceof SyntaxError)) throw error;
    }
  }
  return assistantResponseBlocks(text, streaming, openReferences);
}

function partialBlocks(value: Record<string, unknown>): readonly StructuredContentBlock[] {
  const content = value.delta ?? value.result ?? value.text ?? value;
  if (typeof content === 'string') return resultBlocks(content, true);
  return [{ id: 'live-result', state: 'ready', content: {
    type: 'code', data: { content: JSON.stringify(content, null, 2), language: 'json' },
  } }];
}

type RequestOutcome = 'incomplete' | 'expired' | 'skipped';
type ToolDecision = { state: 'approved' | 'denied'; parameters?: string };

function toolValue(entry: ChatEntry, stoppedWithAgent: boolean, decision?: ToolDecision, outcome?: RequestOutcome): ToolCallReaderValue {
  const raw = entry.input?.trim() ? entry.input : decision?.parameters;
  const input = raw ? { content: decision ? redactToolInput(raw) : raw, language: 'json' } : undefined;

  if (decision?.state === 'denied') return {
    id: entry.id, activity: { label: entry.name || 'Tool', status: 'skipped' },
    input, inputDecision: decision.state,
    blocks: [],
  };
  const status = outcome ?? entry.status;
  const string = (value: unknown) => typeof value === 'string' ? value : undefined;
  const progress = status === 'pending' ? entry.progress : undefined;
  const result = resultBlocks(entry.text);
  const title = activityProgressLabel(progress) ?? 'Working';
  const preview: ToolCallReaderValue['preview'] = status !== 'pending' ? undefined : entry.partial
    ? { type: 'delta', blocks: partialBlocks(entry.partial) } : progress
      ? { type: 'progress', value: { id: entry.id + ':progress', title, phase: string(progress.phase), detail: string(progress.detail) ?? string(progress.message), active: true } }
      : undefined;
  return {
    id: entry.id,
    activity: { label: entry.name || 'Tool', status,
      statusLabel: stoppedWithAgent ? 'Stopped' : status === 'failed' ? 'Error' : status === 'incomplete' ? 'Unavailable' : undefined,
      live: progress ? { phase: 'working', message: title } : undefined,
      resultAvailability: preview ? 'partial' : result.length ? 'final' : undefined },
    input, inputDecision: decision?.state,
    blocks: result, preview,
  };
}

const subAgentRunLabels = {
  completed: 'finished',
  failed: 'failed',
  cancelled: 'stopped',
  stopping: 'stopping',
  approval: 'waiting for approval',
  parent_reply: 'waiting for parent',
  running: 'running',
  queued: 'queued',
} as const;

type SubAgentRunStatus = keyof typeof subAgentRunLabels;

function subAgentRunStatus(work: NonNullable<ReturnType<typeof backgroundActivity>>): SubAgentRunStatus {
  if (work.outcome !== 'pending') return work.outcome;
  if (work.state === 'queued') return 'queued';
  if (work.state === 'cancel-requested') return 'stopping';
  if (work.blocker === 'approval' || work.blocker === 'parent_reply') return work.blocker;
  return 'running';
}

function backgroundRunSummary(conversation: LiveChatConversation, batch: readonly ChatEntry[]): string {
  const counts = new Map<SubAgentRunStatus, number>();
  for (const entry of batch) {
    const status = subAgentRunStatus(backgroundActivity(conversation, entry)!);
    counts.set(status, (counts.get(status) ?? 0) + 1);
  }
  const parts: string[] = [];
  for (const status of Object.keys(subAgentRunLabels) as SubAgentRunStatus[]) {
    const count = counts.get(status);
    if (!count) continue;
    const noun = parts.length ? '' : count === 1 ? ' sub-agent run' : ' sub-agent runs';
    parts.push(`${count}${noun} ${subAgentRunLabels[status]}`);
  }
  return parts.join(', ');
}

function savedResponseActivity(conversation: LiveChatConversation) {
  const { active, busy, error, savedReply } = conversation;
  if (!active || busy || error || !savedReply?.phase) return undefined;
  const { phase, rootCallId } = savedReply;
  const entry = rootCallId && conversation.entries.find(entry => entry.kind === 'assistant' && entry.callId === rootCallId);
  return {
    entryId: entry ? entry.id : undefined,
    phase,
    message: phase === 'working' ? 'Working on it...' : 'Waiting for input',
  };
}

export type CheckpointRequests = Partial<Record<Exclude<ChatCheckpointAction['kind'], 'wiki'>, (entry: ChatEntry) => void>> & { agentIcon?: (id?: string, name?: string, icon?: string) => IconSource | undefined; wikiHref?: (path: string) => string };

export function projectCheckpoint(entry: ChatEntry, requests: CheckpointRequests = {}): ChatTimelineEntry {
  const checkpoint = entry.checkpoint;
  const timestamp = checkpoint?.timestamp === undefined ? undefined : checkpointTime(checkpoint.timestamp);
  if (checkpoint?.type === 'history') {
    return { kind: 'history-compaction-item', value: {
      id: entry.id, label: entry.text, compactedMessageCount: checkpoint.count, summary: checkpoint.summary,
      timestamp: timestamp?.label, timestampTitle: timestamp?.title, timestampDateTime: timestamp?.dateTime,
    } };
  }
  const internal = checkpoint?.action;
  const request = internal && internal.kind !== 'wiki' ? requests[internal.kind] : undefined;
  const wikiHref = internal?.kind === 'wiki' ? requests.wikiHref?.(internal.path) : undefined;
  const action = internal && request ? { kind: 'request' as const, id: internal.kind, label: internal.label }
    : internal && wikiHref ? { kind: 'link' as const, href: wikiHref, label: internal.label }
      : !internal && checkpoint?.source ? { kind: 'link' as const, ...checkpoint.source } : undefined;
  const icon = checkpoint?.paused ? tablerIconSource('player-pause')
    : checkpoint?.rootAgent ? requests.agentIcon?.(entry.agentId) ?? tablerIconSource('robot')
      : checkpoint?.modelId ? modelProviderIconSource(checkpoint.modelId, checkpoint.provider) : undefined;
  return { kind: 'system-event-item', value: {
    id: entry.id, text: entry.text, kind: checkpoint?.kind, timestamp, action,
    icon,
    onAction: request && (() => request(entry)),
  } };
}

export type RecordedChatConversation = Pick<LiveChatConversation, 'id' | 'title' | 'agentId' | 'agentName' | 'entries' | 'active'>;
export type RecordedChatPart = 'response' | 'activity' | 'artifacts';

export function projectRecordedConversation(
  conversation: RecordedChatConversation,
  options: { part?: RecordedChatPart; canOpenArtifacts?: boolean },
): readonly ChatTimelineEntry[] {
  const entries = projectTimeline({
    ...conversation, viewId: conversation.id, canSend: false, persisted: true, loading: false, revalidating: false,
    busy: false, stopping: false, uncertain: false, error: '', draft: '', queue: [], artifact: null,
    pickWorkStatus: createChatStatusPicker(),
  }, undefined, undefined, false, undefined, undefined, { canOpenArtifacts: options.canOpenArtifacts === true });
  const visible = entries.map(row => row.kind === 'main-agent-turn' && row.value.status === 'pending' && !row.value.blocks.length
    ? { ...row, value: { ...row.value, streamState: undefined } } : row);
  if (!options.part) return visible;
  const comparison = visible.flatMap(row => {
    if (row.kind !== 'main-agent-turn' || !row.timeline?.length) return [row];
    if (row.value.status === 'completed') return row.timeline;
    if (row.value.status === 'pending') return [...row.timeline, { ...row, timeline: undefined }];
    return [row];
  });
  return comparison.filter(row => {
    if (row.kind === 'assistant-response-item' || row.kind === 'main-agent-turn') return options.part === 'response';
    if (row.kind === 'artifact-result-item' || row.kind === 'content-group') return options.part === 'artifacts';
    return options.part === 'activity';
  });
}

function joinInlineTrends(items: readonly ChatTurnItem[], artifacts: Map<string, ChatArtifactRef>, conversation: LiveChatConversation) {
  type Prose = { kind: 'text'; text: string; trends?: InlineTrend[] };
  const result: (Exclude<ChatTurnItem, {kind:'text'}> | Prose)[] = [];
  for (const item of items) {
    const previous = result.at(-1);
    if (item.kind === 'text' && previous?.kind === 'text' && previous.trends) {
      previous.text += item.text;
      continue;
    }
    if (item.kind === 'artifact' && !item.layout) {
      const ref = artifacts.get(item.id);
      const trend = conversation.inlineTrends?.get(item.id);
      if (ref?.type === 'sparkline' && ref.state === 'ready' && trend &&
          trend.revision === conversation.artifactRevisions?.get(item.id) &&
          (ref.displayMode ?? conversation.artifactTypes?.get(ref.type)?.display_mode) === 'inline') {
        const prose: Prose = previous?.kind === 'text' ? previous : { kind: 'text', text: '' };
        if (prose !== previous) result.push(prose);
        const index = (prose.trends ??= []).push(trend.value) - 1;
        prose.text += `<sparkline id="${index}"/>`;
        artifacts.delete(item.id);
        continue;
      }
    }
    result.push(item.kind === 'text' ? { ...item } : item);
  }
  return result;
}

export function projectTimeline(
  conversation: LiveChatConversation,
  activity = savedResponseActivity(conversation),
  media?: InlineMediaAccess & { readonly canWrite: boolean },
  canDismiss = false,
  messageActions?: MessageActions,
  requests?: CheckpointRequests,
  recorded?: { readonly canOpenArtifacts: boolean },
): readonly ChatTimelineEntry[] {
  const canChange = canChangeChatHistory(conversation);
  const children = new Map<string, ChatEntry[]>();
  const parents = new Map<string, ChatEntry>();
  const requestOutcomes = new Map<ChatEntry, RequestOutcome>();
  const savedPreviews = new Set<string>();
  for (const entry of conversation.entries) {
    if (entry.kind === 'assistant' || entry.kind === 'agent') parents.set(entry.id, entry);
    for (const ref of entry.artifacts ?? []) if (ref.state === 'ready') savedPreviews.add(ref.id);
  }
  for (const entry of conversation.entries) {
    if (entry.callId && parents.get(entry.id) === entry && !parents.has(entry.callId)) parents.set(entry.callId, entry);
  }
  const seenParents = new Set<ChatEntry>();
  const decisions = new Map<ChatEntry, ToolDecision>();
  const toolsById = new Map(conversation.entries.filter(entry => entry.kind === 'tool').map(tool => [tool.id, tool]));
  const roots: ChatEntry[] = [];
  for (const entry of conversation.entries) {
    const parent = entry.parentId ? parents.get(entry.parentId) : undefined;

    if (parent && parent !== entry && (seenParents.has(parent) || parent.kind === 'assistant' && (!parent.parentId || parent.parentId === parent.callId))) {
      const request = entry.interaction;
      const tool = request?.toolCallId ? toolsById.get(request.toolCallId) : undefined;
      if (request && tool?.parentId && parents.get(tool.parentId) === parent) {
        requestOutcomes.delete(tool);
        if (request.type === 'approval' && (request.state === 'approved' || request.state === 'denied')) {
          decisions.set(tool, { state: request.state, parameters: request.review?.parameters ?? request.parameters });
          if (request.state === 'denied') requestOutcomes.set(tool, 'skipped');
          continue;
        }
        if (tool.status === 'pending') {
          const { state } = request;
          if (state === 'expired' || state === 'skipped') requestOutcomes.set(tool, state);
          else if (state === 'cancelled' || state === 'unavailable' || (state === 'open' && !conversation.canSend)) {
            requestOutcomes.set(tool, 'incomplete');
          }
        }
      }
      const entries = children.get(parent.id) ?? [];
      entries.push(entry);
      children.set(parent.id, entries);
    } else roots.push(entry);
    if (entry.kind === 'assistant' || entry.kind === 'agent') seenParents.add(entry);
  }

  const isBackground = (entry: ChatEntry) => entry.kind === 'agent' && Boolean(backgroundActivity(conversation, entry));
  const hasActiveWork = (child: ChatEntry): boolean =>
    child.kind !== 'interaction' && ((backgroundActivity(conversation, child)?.outcome ?? requestOutcomes.get(child) ?? child.status) === 'pending' ||
      (children.get(child.id)?.some(hasActiveWork) ?? false));
  const hasActiveBackground = (entry: ChatEntry): boolean =>
    isBackground(entry) && hasActiveWork(entry) || (children.get(entry.id)?.some(hasActiveBackground) ?? false);

  function requestRow(entry: ChatEntry): ChatTimelineEntry | undefined {
    const request = entry.interaction;
    if (!request) return;
    const submission = conversation.interactionSubmissions?.get(entry.id);
    const available = conversation.canSend && !conversation.stopping && !conversation.loading;
    if (request.type === 'approval') {
      const outcome = { open: undefined, cancelled: undefined, unavailable: undefined,
        approved: 'Approved', denied: 'Declined', expired: 'Approval expired', bypassed: 'Approval bypassed' }[request.state];
      const unavailable = request.state === 'cancelled' || request.state === 'unavailable';
      const state = outcome ? 'resolved' : unavailable || !conversation.canSend ? 'unavailable'
        : submission === 'unconfirmed' ? 'unconfirmed' : submission === 'submitted' ? 'submitted' : 'pending';
      return { kind: 'approval-card', value: {
        id: entry.id, title: request.tool, description: request.description, state, outcome,
        review: request.review ? { id: entry.id, ...request.review } : { id: entry.id, summary: [], parameters: request.parameters, invalidParameters: request.parameters === undefined },
        actions: state === 'pending' && available && submission !== 'sending' ? ['approve', 'deny'] : [],
      } };
    }
    const state = request.state !== 'open' ? request.state
      : recorded ? 'unavailable' : submission === 'sending' ? 'pending' : submission === 'submitted' ? 'submitted' : submission === 'error' ? 'error' : 'open';
    return { kind: 'question-interaction', value: {
      id: entry.id, label: request.questions.length === 1 ? request.questions[0]!.prompt : 'Questions',
      questions: request.questions, answers: request.answers, state, presentation: 'compact',
      allowSkip: !recorded && request.state === 'open',
      collapseResolved: true,
      requestState: available ? 'available' : 'unavailable',
      message: state === 'error' ? 'Couldn’t submit your response.' : undefined,
    } };
  }

  function agentActivity(entry: ChatEntry, nested: readonly ChatEntry[]): Pick<ToolCallReaderValue['activity'], 'live' | 'collapsedLive'> {
    const live = subAgentLiveStatus(entry, conversation.pickWorkStatus);
    if (!live) return {};
    const active = nested.filter(hasActiveWork);
    if (!active.length) return { live };
    const agents = active.filter(child => child.kind === 'agent').length;
    const tools = active.length - agents;
    const summary = [agents && (agents + (agents === 1 ? ' agent' : ' agents')), tools && (tools + (tools === 1 ? ' tool' : ' tools'))]
      .filter(Boolean).join(' and ') + ' running';
    const child = active[0]!;
    const childActivity = active.length === 1 && child.kind === 'agent' ? agentActivity(child, children.get(child.id) ?? []) : undefined;
    const message = active.length === 1 ? childActivity?.collapsedLive?.message ?? childActivity?.live?.message ?? activityProgressLabel(child.progress) : undefined;
    const structural = { phase: 'working', message: summary } as const;
    return {
      live: message === live.message ? structural : live,
      collapsedLive: message ? { phase: 'working', message } : structural,
    };
  }

  function artifactRows(entry: ChatEntry, artifact: ChatArtifactRef): ChatTimelineEntry[] {
    const rows: ChatTimelineEntry[] = [];
    const id = (entry.viewId ?? entry.id) + ':' + artifact.id;
    const { type } = artifact;
    const marker = artifactAttention(conversation.attentionMarkers, artifact.id);
    const attention = marker && (marker.kind === 'needs_approval' ? 'approval' : 'review');
    const spec = conversation.artifactTypes?.get(type);
    const inline = media && (artifact.displayMode ?? spec?.display_mode) === 'inline';
    if (artifact.state === 'partial' && savedPreviews.has(artifact.id)) return [];
    const phase = artifact.update?.artifactState?.stream_status;
    const image = type === 'generated_image';
    const visual = image || type === 'html_canvas' || type === 'motion_html_canvas' || type === 'magazine';
    const loadingShape = artifactLoadingShape(type);
    if (inline && (visual || loadingShape) && artifact.state === 'partial' && entry.status === 'pending' &&
        phase !== 'error' && phase !== 'cancelled' && phase !== 'complete') {
      const content = artifact.update?.content;
      const ratio = content && typeof content === 'object' && 'aspect_ratio' in content ? content.aspect_ratio : undefined;
      const [width, height] = typeof ratio === 'string' && /^\d+:\d+$/.test(ratio) ? ratio.split(':').map(Number) : [1, 1];
      return [{ kind: 'inline-media', value: {
        id: id + ':generating', title: artifact.title, active: media.active, loadingShape,
        async load() {
          if (loadingShape) return { pending: true as const };
          if (type === 'html_canvas') return { generation: { kind: 'canvas', label: 'Creating canvas…', ratio: 12 / 5 } };
          return { generation: {
            kind: image ? 'image' : type === 'magazine' ? 'magazine' : 'canvas',
            ratio: image ? width! / height! : undefined,
          } };
        },
      } }];
    }
    if (inline && artifact.state === 'ready') {
      rows.push({ kind: 'inline-media', value: {
        id: id + ':' + type,
        revision: conversation.artifactRevisions?.get(artifact.id),
        artifactLabel: artifactLabel(type),
        readError: reason => artifactReadError(reason, artifactLabel(type)),
        title: artifact.title, active: media.active, canWrite: media.canWrite, loadingShape,
        async load(signal) {
          const source = await retryRead(attempt => media.read(artifact.id, attempt), signal);
          if (source.id !== artifact.id || source.type !== type) throw new Error('Artifact identity changed.');
          if (loadingShape && source.generating && type !== 'report') return { pending: true as const };
          const selection: ChatArtifactSelection = { ref: artifact, status: 'ready', value: source };
          return (canWrite: boolean) => {
            const preview = media.project?.(selection, canWrite, id) ?? projectChatArtifact(selection, canWrite);
            if (preview?.status !== 'ready') throw new Error('Preview unavailable.');
            return { ...preview.body, downloadContent: source.content };
          };
        },
      } });
      if (!attention) return rows;
    }
    const canOpen = (recorded?.canOpenArtifacts ?? true) && !inline;
    const actions = canOpen ? [{ id: 'open-artifact', label: 'Open ' + artifact.title }] : [];
    if (marker && attention && canDismiss) actions.push({
      id: 'dismiss-attention', label: 'Dismiss ' + attention + ' alert for ' + artifact.title,
      ...conversation.attentionPending && { disabled: true, pending: conversation.attentionPending.includes(marker.id) },
    });
    const state = artifact.actionState ?? artifact.update?.artifactState;
    const action = spec?.stateActions?.find(key => state?.[key] === true);
    const actionLabel = action === 'saved' && type === 'draft_artifact_renderer' ? 'Created'
      : action && action.charAt(0).toUpperCase() + action.slice(1).replaceAll('_', ' ');
    const progress = artifact.planProgress;
    const stateKind = artifact.state;
    const failureLabel = artifact.failureReason === 'cancelled' ? 'Cancelled'
      : artifact.failureReason === 'failed' ? 'Failed' : 'Unavailable';
    rows.push({ kind: 'artifact-result-item', value: {
      id, artifactId: artifact.id, type, label: artifact.title, summary: '',
      presentation: 'inline', icon: chatArtifactIcon(artifact.type),
      state: stateKind === 'error' ? 'unavailable' : stateKind,
      statusLabel: stateKind === 'error' ? failureLabel
        : artifact.state === 'partial' ? artifact.progressLabel || artifact.statusLabel || spec?.in_progress_status || undefined
        : progress ? `${progress.completed} of ${progress.total} complete`
        : actionLabel || artifact.statusLabel || spec?.default_status,
      selected: conversation.artifact?.ref.id === artifact.id,
      attention, actions,
    } });
    return rows;
  }

  function orderedTurn(entry: ChatEntry, name: string, nested: readonly ChatEntry[]): ChatTimelineEntry[] {
    const turnId = entry.viewId ?? entry.id;
    const remaining = new Map(nested.map(child => [child.id, child]));
    const artifacts = new Map(entry.artifacts?.map(artifact => [artifact.id, artifact]));
    const timeline: ChatTimelineEntry[] = [];
    let batch: ChatEntry[] = [];
    let lastBoundary = '';
    const flush = () => {
      if (!batch.length) return;
      const background = isBackground(batch[0]!);
      if (entry.kind === 'agent' && !background) {
        timeline.push(...rows(batch));
        batch = [];
        return;
      }
      const active = background ? batch.some(hasActiveWork)
        : batch.some(hasActiveBackground) || entry.status === 'pending' && batch.some(hasActiveWork);
      const label = background ? backgroundRunSummary(conversation, batch)
        : (active ? 'Running ' : 'Ran ') + batch.length + (batch.length === 1 ? ' step' : ' steps');
      timeline.push({ kind: 'activity-group', value: {
        id: turnId + ':activity:' + batch[0]!.id,
        label,
        state: active ? 'active' : 'closed',
      }, children: rows(batch) });
      batch = [];
    };
    const appendCall = (child: ChatEntry) => {
      if (batch.length && isBackground(batch[0]!) !== isBackground(child)) flush();
      batch.push(child);
    };
    let group: { layout: ChatLayout; children: ChatTimelineEntry[] } | undefined;
    const rawItems = entry.timeline ?? [{ kind: 'text', text: entry.text }];
    const items = conversation.inlineTrends && media
      ? joinInlineTrends(rawItems, artifacts, conversation) : rawItems;
    const lastExchange = items.reduce((last, item, index) => item.kind === 'exchange' ? index : last, -1);
    let exchange: { id: string; label: string; state: 'waiting' | 'ready'; messages: ExchangeRecord[] } | undefined;
    for (const [index, item] of items.entries()) {
      if (item.kind !== 'exchange') exchange = undefined;
      if (item.kind === 'call') {
        const child = remaining.get(item.callId);
        if (child) {
          appendCall(child);
          remaining.delete(item.callId);
          lastBoundary = item.callId;
        }
      } else if (item.kind === 'interaction') {
        const child = remaining.get(item.id);
        if (!child) continue;
        flush();
        const row = requestRow(child);
        if (row) timeline.push(row);
        lastBoundary = item.id;
        remaining.delete(item.id);
      } else if (item.kind === 'checkpoint') {
        flush();
        timeline.push(projectCheckpoint(item.entry, requests));
        lastBoundary = item.entry.id;
      } else if (item.kind === 'artifact') {
        const artifact = artifacts.get(item.id);
        if (!artifact) continue;
        flush();
        const cards = artifactRows(entry, artifact);
        if (item.layout) {
          if (group?.layout.start !== item.layout.start || timeline.at(-1)?.kind !== 'content-group') {
            group = { layout: item.layout, children: [] };
            timeline.push({ kind: 'content-group', value: {
              id: turnId + ':layout:' + item.id, presentation: item.layout.presentation,
            }, children: group.children });
          }
          group.children.push(...cards);
        } else timeline.push(...cards);
        lastBoundary = 'artifact:' + artifact.id;
        artifacts.delete(item.id);
      } else if (item.kind === 'exchange') {
        flush();
        lastBoundary = item.id;
        const awaitingReply = index === lastExchange && item.direction === 'received' && item.awaitingReply &&
          backgroundActivity(conversation, entry)?.blocker === 'parent_reply';
        if (!exchange) {
          exchange = { id: item.id, label: 'Agent messages', state: 'ready', messages: [] };
          timeline.push({ kind: 'agent-exchange-item', value: exchange });
        }
        exchange.messages.push({ ...item, label: 'From ' + item.author, awaitingReply });
        if (awaitingReply) exchange.state = 'waiting';
      } else if (item.kind === 'reasoning') {
        if (!item.text.trim()) continue;
        const text = item.text.replace(/\*\*\*\*/g, '**\n**').replace(/([^\n*])(\*\*[A-Z])/g, '$1\n$2');
        const heading = /^\s*\*\*([^*]+)\*\*/.exec(text);
        const summary = text.slice(heading?.[0].length ?? 0).trim() || text.trim();
        flush();
        lastBoundary = turnId + ':reasoning:' + item.id;
        timeline.push({ kind: 'reasoning-item', value: {
          id: lastBoundary,
          label: heading?.[1]?.trim() || 'Reasoning',
          summary,
          state: entry.status === 'pending' && index === items.length - 1 ? 'pending' : 'ready',
          presentation: entry.kind === 'agent' ? 'section' : 'inline',
        } });
      } else {
        const streaming = entry.status === 'pending' && index === items.length - 1;
        const trends = 'trends' in item && Array.isArray(item.trends) ? item.trends : undefined;
        const render = entry.kind === 'agent' && !trends ? resultBlocks : assistantResponseBlocks;
        const content = render(item.text, streaming, messageActions?.openConversationReferences, trends);
        if (!content.length) continue;
        flush();
        timeline.push({ kind: 'assistant-response-item', value: {
          id: turnId + ':text:' + lastBoundary, label: name + ' response', author: name, showAuthor: false,
          blocks: content, state: streaming ? 'streaming' : 'ready', showStreamingStatus: false,
        } });
      }
    }
    for (const child of remaining.values()) if (child.kind !== 'interaction') appendCall(child);
    flush();
    for (const child of remaining.values()) {
      if (child.kind !== 'interaction') continue;
      const row = requestRow(child);
      if (row) timeline.push(row);
    }
    if (entry.structuredPreview && entry.status === 'pending') {
      timeline.push({kind:'assistant-response-item', value:{
        id:turnId+':preview', label:'Draft JSON', author:'Draft JSON', showAuthor:true,
        blocks:[{id:'draft',state:'ready',content:{type:'code',data:{language:'json',content:entry.structuredPreview}}}],
        state:'streaming', showStreamingStatus:false,
      }});
    }
    if (entry.error && timeline.length) timeline.push({ kind: 'system-event-item', value: { id: turnId + ':error', text: entry.error } });
    for (const artifact of artifacts.values()) timeline.push(...artifactRows(entry, artifact));
    return timeline;
  }

  function rows(entries: readonly ChatEntry[], insideComparison = false): ChatTimelineEntry[] {
    return entries.flatMap(entry => {
      const value: ChatTimelineEntry[] = [];
      const name = entry.kind === 'agent'
        ? (entry.name || 'Called agent').replace(/([a-z])SubAgent$/, '$1 Sub-Agent')
        : entry.name || conversation.agentName;
      const nested = children.get(entry.id);
      switch (entry.kind) {
        case 'user':
          value.push({ kind: 'user-message-item', value: {
            id: entry.id, label: 'Your message', author: 'You', blocks: [], plainText: entry.text,
            plainTextMentions: messageActions?.openConversationReferences ? 'open' : 'show',
            attachments: messageActions?.attachments?.(entry) ?? entry.attachments,
            ...(messageActions && entry.savedMessage && {
              timestamp: messageTimestamp(entry.savedMessage.timestamp),
              actions: conversation.canSend ? [
                ...((entry.savedMessage.replayText ?? entry.text).trim() || entry.savedMessage.attachmentIds?.length
                  ? [{ id: 'replay', label: 'Replay message', disabled: !canChange || !messageActions.canReplay }] : []),
                ...(entry.text.trim() ? [{ id: 'share', label: 'Share message' }] : []),
                ...(messageActions.delete ? [{ id: 'delete', label: 'Delete message', disabled: !canChange }] : []),
              ] : [],
            }),
          } });
          break;
        case 'assistant': {
          const id = entry.agentId ?? conversation.agentId;
          const agent = { id, name, icon: requests?.agentIcon?.(id, name, entry.agentIcon) };
          const tools = nested?.filter(child => child.kind !== 'interaction');
          const savedActivity = activity?.entryId === entry.id ? activity : undefined;
          const status = savedActivity ? 'pending' : entry.status;
          if (status === 'failed' && entry.canRetry !== undefined && !nested?.length && !entry.artifacts?.length &&
              (!entry.text || entry.text.startsWith('**Error**:'))) {
            const prompt = responsePrompt(conversation, entry);
            const retry = !insideComparison && entry.canRetry && conversation.canSend && messageActions && prompt &&
              ((prompt.savedMessage?.replayText ?? prompt.text).trim() || prompt.savedMessage?.attachmentIds?.length);
            value.push({ kind: 'agent-error-item', value: {
              id: entry.id, agent,
              label: "We're temporarily unable to complete your request.",
              message: entry.error!, announcement: 'polite',
              actions: retry ? [{ id: 'retry', label: 'Retry', disabled: !canChange || !messageActions.canReplay }] : [],
            } });
            break;
          }
          const hasBody = entry.structuredPreview || entry.timeline || entry.artifacts?.length && (insideComparison || entry.text.trim() || nested?.length || status === 'pending');
          const ordered = hasBody ? orderedTurn(status === entry.status ? entry : { ...entry, status }, name, nested ?? []) : undefined;
          const activeCalls = status === 'pending' ? (nested ?? []).filter(hasActiveWork) : [];
          const elapsed = conversation.workStartedAt === undefined ? 0 : Date.now() - conversation.workStartedAt;
          if (insideComparison || status === 'pending' || ordered?.length || entry.text.trim() || !entry.artifacts?.length || nested?.length) {
            value.push({ kind: 'main-agent-turn', value: {
              id: entry.viewId ?? entry.id, label: name + ' response', agent, status,
              live: savedActivity ? { phase: savedActivity.phase, message: savedActivity.message }
                : mainAgentLiveStatus(entry, activeCalls, Boolean(tools?.length), elapsed, conversation.stopping, conversation.pickWorkStatus),
              blocks: ordered ? [] : assistantResponseBlocks(artifactAuthoringText(entry.text, status === 'pending'), status === 'pending', messageActions?.openConversationReferences),
              streamState: status === 'pending' ? 'streaming' : status === 'completed' ? 'ready' : 'interrupted',
              work: tools?.length ? { label: 'Tool and agent activity', state: status === 'pending' || tools.some(hasActiveWork) ? 'active' : 'closed', presentation: 'agent-title' } : undefined,
              error: !savedActivity && entry.error && !ordered?.length ? { label: 'Response interrupted', message: entry.error } : undefined,
            }, ...(ordered ? { timeline: ordered } : { children: rows(nested ?? []) }) });
            if (!insideComparison && messageActions && entry.savedMessage && status === 'completed') {
              const { feedback, feedbackAvailable, timestamp } = entry.savedMessage;
              const showFeedback = messageActions.feedback && feedbackAvailable !== false && (conversation.canSend || feedback);
              const prompt = responsePrompt(conversation, entry);
              const canRegenerate = conversation.canSend && prompt &&
                ((prompt.savedMessage?.replayText ?? prompt.text).trim() || prompt.savedMessage?.attachmentIds?.length);
              const canCopy = Boolean(entry.text.trim());
              const canTest = messageActions.testInAgentLab && conversation.canSend && prompt && feedbackAvailable !== false;
              const comparison = canRegenerate && messageActions.models?.length ? {
                models: messageActions.models,
                defaultModelId: prompt.savedMessage?.replayModel ?? messageActions.defaultModelId,
                disabled: !canChange || !messageActions.canReplay,
              } : undefined;
              if (canCopy || canRegenerate || canTest || timestamp || showFeedback) {
                value.push({ kind: 'response-actions', value: {
                  id: responseActionId(entry), timestamp: messageTimestamp(timestamp),
                  actionMenu: true,
                  actions: [
                    ...(canCopy ? [{ id: 'copy' as const }] : []),
                    ...(canTest ? [{ id: 'test-in-agent-lab' as const, disabled: !canChange }] : []),
                    ...(canRegenerate ? [{ id: 'regenerate' as const, label: 'Regenerate response', disabled: !canChange || !messageActions.canReplay }] : []),
                  ],
                  feedback: showFeedback ? {
                    value: feedback === 'thumbs_up' ? 'positive' : feedback === 'thumbs_down' ? 'negative' : null,
                    readOnly: !conversation.canSend, disabled: !canChange,
                  } : undefined,
                  comparison,
                } });
              }
            }
          }
          return ordered ? value : [...value, ...(entry.artifacts ?? []).flatMap(artifact => artifactRows(entry, artifact))];
        }
        case 'tool': {
          const parent = entry.status === 'cancelled' && entry.parentId ? parents.get(entry.parentId) : undefined;
          const stoppedWithAgent = parent !== undefined && children.get(parent.id)?.includes(entry) === true &&
            backgroundActivity(conversation, parent)?.state === 'stopped';
          value.push({ kind: 'tool-call-reader', value: toolValue(entry, stoppedWithAgent, decisions.get(entry), requestOutcomes.get(entry)) });
          break;
        }
        case 'agent': {
          const background = backgroundActivity(conversation, entry);
          const status = background?.outcome ?? entry.status;
          const activity = !background ? agentActivity(entry, nested ?? [])
            : background.state !== 'running' ? {}
              : background.waiting ? { live: { phase: 'waiting' as const, message: name + ' · ' + background.waiting } }
                : entry.progress ? { live: { phase: 'working' as const, message: name + ' · ' + (activityProgressLabel(entry.progress) ?? 'Working') } }
                  : {};
          const ordered = entry.timeline || entry.artifacts?.length || nested?.some(isBackground)
            ? orderedTurn(entry, name, nested ?? []) : undefined;
          value.push({ kind: 'agent-call', value: {
            id: entry.id, agent: { id: entry.agentId ?? entry.id, name, icon: requests?.agentIcon?.(entry.agentId, entry.agentKey ?? entry.name, entry.agentIcon) }, activity: {
              label: name, status, presentation: 'agent',
              startExpanded: entry.startExpanded, hasLiveProgress: Boolean(entry.progress),
              ...activity,
              ...(background && { background: { state: background.state, canCancel: background.canCancel } }),
            },
            actions: background?.canCancel ? [background.state === 'cancel-failed'
              ? { id: 'retry-stop', label: 'Retry stopping ' + name } : { id: 'cancel', label: 'Stop ' + name }] : undefined,
            input: { content: background ? delegationAssignment(entry.input) : entry.input ?? '', language: 'plaintext' },
            blocks: status === 'pending' && entry.partial ? partialBlocks(entry.partial)
              : ordered ? [] : resultBlocks(entry.text, status === 'pending', messageActions?.openConversationReferences),
          }, children: ordered ?? rows(nested ?? []) });
          return value;
        }
        case 'notice':
          value.push(projectCheckpoint(entry, requests));
          break;
        case 'interaction': {
          const row = requestRow(entry);
          if (row) value.push(row);
          break;
        }
      }
      return [...value, ...(entry.artifacts ?? []).flatMap(artifact => artifactRows(entry, artifact))];
    });
  }
  const comparisons = new Map<string, ChatEntry[]>();
  for (const entry of roots) {
    if (!entry.comparison) continue;
    const { groupId } = entry.comparison;
    const group = comparisons.get(groupId) ?? [];
    group.push(entry);
    comparisons.set(groupId, group);
  }
  const rendered = new Set<string>();
  const projected = roots.flatMap((entry): ChatTimelineEntry[] => {
    const groupId = entry.comparison?.groupId;
    const peers = groupId ? comparisons.get(groupId) : undefined;
    if (!groupId || !peers || peers.length < 2) return rows([entry]);
    if (rendered.has(groupId)) return [];
    rendered.add(groupId);
    const variantRows = rows(peers, true);
    const variants = withModelLabels(peers.map(peer => {
      const model = peer.model?.id;
      const choice = messageActions?.modelCatalog?.find(option => option.value === model);
      return { peer, model, label: choice?.label, provider: choice?.provider };
    }));
    return [{
      kind: 'comparison-group',
      value: {
        id: groupId,
        readOnly: !canChange || peers.some(peer => peer.status === 'pending'),
        variants: variants.map(({ peer, model, label }) => ({
          id: peer.viewId ?? peer.id, index: peer.comparison!.index,
          model: model ? label : undefined,
          temperature: peer.comparison!.temperature, recommended: peer.comparison!.recommended,
          status: peer.status === 'failed' ? 'error' : peer.status === 'cancelled' ? 'cancelled' : peer.status === 'completed' ? 'ready' : undefined,
        })),
      },
      variants: variantRows.filter(row => row.kind === 'main-agent-turn'),
    }, ...variantRows.filter(row => row.kind !== 'main-agent-turn')];
  });
  const goal = conversation.goalCheckpoint;
  const goalTrigger = goal?.checkpoint?.type === 'event' && goal.checkpoint.trigger;
  if (goal && goalTrigger && !roots.some(entry =>
    entry.checkpoint?.type === 'event' && entry.checkpoint.trigger === goalTrigger && entry.text === goal.text)) {
    return [...projected, projectCheckpoint(goal, requests)];
  }
  return projected;
}

export function projectChatArtifact(selection: ChatArtifactSelection | null, canWrite = false, onClose = () => {}): ChatWorkspaceArtifact | undefined {
  if (!selection) return undefined;
  const { id, title, type } = selection.ref;
  const base = {
    id, title, artifactLabel: artifactLabel(type), icon: chatArtifactIcon(type),
    refreshFailure: selection.status === 'ready' ? selection.failure : undefined,
    panelLayout: {
      maximumWidth: type === 'records_table' ? 960 : 640,
    },
  };
  if (selection.status === 'error' && selection.failure) return { ...base, status: 'error', ...selection.failure };
  if (selection.ref.state === 'error') {
    const message = selection.ref.failureReason === 'cancelled' ? 'Generation was cancelled.'
      : selection.ref.failureReason === 'failed' ? 'Generation failed.' : 'This artifact is unavailable.';
    return { ...base, status: 'error', message, retryable: false };
  }
  if (selection.status === 'error') return { ...base, status: 'error', message: 'Couldn’t load this artifact.' };
  const source = selection.value;
  if (source && (source.id !== id || source.type !== type)) {
    return { ...base, status: 'error', message: 'This artifact could not be verified.', retryable: false };
  }
  const loadingShape = artifactLoadingShape(type);
  if (!source || (source.generating && loadingShape && type !== 'report')) return { ...base, status: 'loading', loadingShape };
  if (source.type === 'map') {
    const title = source.title === 'Artifact' ? base.title : source.title;
    const streamStatus = source.artifactState?.stream_status ?? source.artifactState?.status;
    if (streamStatus === 'error' || streamStatus === 'failed' || streamStatus === 'cancelled') {
      return { ...base, title, status: 'error', message: 'Couldn’t load this map.', retryable: false };
    }
    if (streamStatus === 'pending') return { ...base, title, status: 'loading', loadingShape };
    return { ...base, title, status: 'ready', body: { kind: 'map', value: {
      id: source.id, content: source.content as MapArtifactContent, geography: chatMapGeography,
    } } };
  }
  if (source.type === 'report') {
    const content = source.content;
    const recorded = content && typeof content === 'object' ? Reflect.get(content, 'content') : content;
    const preview = content && typeof content === 'object' ? Reflect.get(content, 'content_preview') : undefined;
    const generating = source.generating || selection.ref.state === 'partial';
    const host = !generating && typeof recorded === 'string' && recorded.trim() ? reportArtifactHost(selection, canWrite) : undefined;
    return {
      ...base, title: source.title, status: 'ready', body: { kind: 'report', host, exportPresentation: 'menu', value: {
        id: source.id, title: source.title, content: typeof recorded === 'string' ? recorded : typeof preview === 'string' ? preview : '',
        state: generating ? 'generating' : 'ready', preview: !host,
      } },
    };
  }
  const projection = projectNativeArtifact(selection, source, canWrite, onClose);
  const body = projection ? selectChatReader(selection, source, canWrite, projection)
    : projectPreparedArtifact(selection, source, onClose, canWrite);
  if (body) return { ...base, title: source.title, status: 'ready', body };
  return {
    ...base, title: source.title, status: 'ready', body: { kind: 'generic', value: {
      id: source.id, content: source.content as RendererJson, generating: source.generating,
      renderSpec: source.renderSpec as Readonly<Record<string, RendererJson>> | null | undefined,
      mdxSource: source.mdxSource, interactive: false,
      loadFile:source.loadFile,
      saveValue:canWrite && !source.generating && selection.ref.state !== 'partial' ? source.saveValue : undefined,
      submitForm: canWrite && !source.generating && selection.ref.state !== 'partial' ? source.submitForm : undefined,
    } },
  };
}

export function projectConversation(conversation: LiveChatConversation, onClose?: () => void, media?: InlineMediaAccess, attentionWrites = false, messageActions?: MessageActions, requests?: CheckpointRequests, projectArtifact?: (selection: ChatArtifactSelection | null, canWrite: boolean, close: () => void) => ChatWorkspaceArtifact | undefined): ChatWorkspaceConversation {
  const { active, busy, canSend, error, loading, revalidating, savedReply, stopping, uncertain, viewId } = conversation;
  const canWrite = canSend && !active && !busy && !loading && !uncertain;
  const activity = savedResponseActivity(conversation);
  const canDismiss = canSend && attentionWrites && conversation.attentionError !== 'unconfirmed';
  const processing = chatProcessing(conversation);
  const canSubmit = canSubmitChatDraft(conversation);
  const timeline = projectTimeline(conversation, activity, media && { ...media, canWrite }, canDismiss, messageActions, requests);
  const queuedRows = (canSend ? conversation.queue ?? [] : []).filter(item => item.id !== conversation.queueDispatchId).map((item): ChatTimelineEntry => ({
    kind: 'user-message-item',
    value: {
      id: item.id, label: 'Your message', author: 'You', blocks: [], plainText: item.text,
      plainTextMentions: messageActions?.openConversationReferences ? 'open' : 'show',
      queueState: item.paused ? 'retry-required' : 'queued',
      timestamp: messageTimestamp(new Date(item.createdAt).toISOString()),
      actions: canSend && (item.text.trim() || item.settings?.attachmentIds?.length) ? [
        { id: 'replay', label: 'Replay message', disabled: processing || !canSubmit || conversation.errorRetryable === false },
        ...(item.text.trim() ? [{ id: 'share', label: 'Share message' }] : []),
        ...(item.text.trim() && messageActions?.delete ? [{ id: 'delete', label: 'Delete message', disabled: true }] : []),
      ] : [],
    },
  }));
  const entries = [...timeline, ...(messageActions?.savedFiles ?? []), ...queuedRows];
  const attentionItems = (conversation.attentionMarkers ?? []).flatMap(marker => {
    if (!marker.artifact) return [];
    const { id, messageId, title, subtitle } = marker.artifact;
    const hosts = conversation.entries.filter(entry => entry.artifacts?.some(ref => ref.id === id));
    const host = hosts.find(entry => entry.id === messageId) ?? hosts[0];
    const ref = host?.artifacts?.find(item => item.id === id);
    const viewId = host?.viewId ?? host?.id;
    return [{
      id: marker.id, kind: marker.kind === 'needs_approval' ? 'approval' as const : 'review' as const,
      title: title === 'Artifact' ? ref?.title || title : title, subtitle,
      entryId: viewId && viewId + ':' + id, messageId: viewId || messageId,
    }];
  });
  const historyPending = loading && !activity;
  const historyMessage = 'Loading conversation…';
  const timelineProgress = historyPending ? {
    message: historyMessage, working: true, centered: true,
  } : activity && !activity.entryId ? {
    message: activity.message, working: activity.phase === 'working', centered: entries.length === 0,
  } : undefined;
  const canStopSaved = processing && canSend && savedReply?.runId && !loading && !revalidating;
  const stop = stopping || conversation.interrupting ? 'pending' : busy || canStopSaved ? 'available' : undefined;
  const message = error || (uncertain ? 'Check the saved response before sending again.' : '');
  const availability: ChatWorkspaceConversation['availability'] = stopping || conversation.interrupting
    ? { status: 'pending', message: '' }
    : historyPending ? { status: 'blocked', reason: historyMessage, showMessage: false }
    : uncertain ? { status: 'blocked', reason: 'Check the saved response before sending again.' }
    : !canSend ? { status: 'blocked', reason: 'This conversation is read only.' }
    : !canSubmit ? { status: 'pending', message: '' }
    : { status: 'available' };
  return {
    id: viewId,
    title: conversation.title,
    resolveMentions: messageActions?.resolveMentions,
    readOnly: !canSend,
    entries,
    timelineProgress,
    availability,
    stop,
    queueing: processing && canSend,
    submittedQueuedMessage: conversation.queueDispatchId,
    feedback: conversation.queueFeedback?.tone === 'critical' ? conversation.queueFeedback : undefined,
    notice: !historyPending && message ? {
      message,
      recovery: conversation.errorRetryable === false ? undefined : {
        label: active || uncertain ? 'Check saved response' : error === backgroundReadError ? 'Refresh subagent activity' : 'Retry loading conversation',
        disabled: busy || revalidating || stopping,
      },
    } : undefined,
    attention: attentionItems.length || conversation.attentionError ? {
      items: attentionItems, canDismiss, pending: Boolean(conversation.attentionPending), error: conversation.attentionError,
    } : undefined,
    artifact: projectArtifact ? projectArtifact(conversation.artifact, canWrite, onClose ?? (() => {})) : projectChatArtifact(conversation.artifact, canWrite, onClose),
  };
}
