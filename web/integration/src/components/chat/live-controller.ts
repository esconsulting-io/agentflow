import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import {
  mountChatConversation, mountChatWorkspace, tablerIconSource, registerMenu, registerMenuItem, renderTablerIcon, type ChatWorkspaceArtifact, type ChatWorkspaceConversation, type ChatWorkspaceRequest, type ChatWorkspaceState, type ComposerDraftInput, type MenuElement, type MenuItemElement, type SplitLayoutElement,
  type ChatConversationHandle, type ChatWorkspaceSlots, type ChatWorkspaceWelcome,
} from '@es-agentflow/acorn-ui-elements';
import { canChangeChatHistory, canSelectChatAgent, chatTurnAgent, createLiveChat, previousTurnModel, responsePrompt, type ChatEntry, type ChatMentionReference, type ChatMentionChoice, type ChatMentionTarget, type ChatModelChange, type ChatModelChoice, type ChatRepository, type ChatSessionContext, type ChatTurnModel, type ConversationReference, type LiveChatConversation } from '../../lib/live-chat.js';
import { artifactReadError, artifactLabel, retryRead } from '../../lib/read-recovery.js';
import { projectCheckpoint, projectConversation, projectChatArtifact, responseActionId, type CheckpointRequests } from '../../lib/live-chat-workspace-view.js';
import { mountChatBlocks } from '../../lib/chat-prepared-artifact.js';
import { createLiveChatFiles } from '../../lib/live-chat-files.js';
import { submittedChatPrompt } from '../../lib/chat-composer-mentions.js';
import { createChatMentionLabels } from '../../lib/chat-mention-labels.js';
import { mountChatAgentPickerLayout } from '../../lib/chat-agent-picker-layout.js';
import { mountChatAttachmentTiles } from '../../lib/chat-attachment-tiles.js';
import { createSentChatAttachments } from '../../lib/live-chat-sent-attachments.js';
import { checkpointReasoningLabel, configurationCheckpointText } from '../../lib/chat-checkpoints.js';
import { effortLabel } from '../../lib/agents/reasoning.js';
import { formatModelName, withModelLabels } from '../../lib/model-display.js';
import { defaultModelRoute } from '../../lib/default-model-route.js';
import { chatQuestionAnswers } from '../../lib/chat-interactions.js';
import { artifactAttention, type ChatAttentionKind } from '../../lib/chat-attention.js';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set.js';

import type { SetInput } from '../../lib/evaluations/contracts.js';
import type { ChatArtifactSelection } from '../../lib/live-chat.js';

export interface LeaveGuard {
  readonly requiresLeaveGuard: boolean;
  requestLeave(proceed: () => void): void;
}
export interface QuestionSetProps extends ChatQuestionSetContext {
  chatLinks: NonNullable<ChatRepository['questionSets']>;
  conversationId: string;
  artifactId: string;
  draft: SetInput;
  saveScope?: string;
  panelTargets: { name: HTMLElement; actions: HTMLElement };
  onTitleChange(title: string): void;
}
export interface ChatOptions {
  repository: ChatRepository; conversationId?: string; showConversationInfo?: boolean; artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  mountQuestionSet?: (element: HTMLElement, props: QuestionSetProps) => LeaveGuard & { dispose(): void };
  artifactRenderers?: object;
  workspaceConversationId?: string | null;
  focused?: boolean;
  hideHeader?: boolean;
  inbox?: boolean;

  sessionContext?: ChatSessionContext;

  defaultAgentId?: string;

  welcome?: ChatWorkspaceWelcome;
}

interface Host {
  id: string;
  ready(): void;
  conversationChange(id: string | null): void;
  changed(): void;
  artifactRenderers: {
    project(id: string, selection: ChatArtifactSelection | null, canWrite: boolean,
      fallback: ChatWorkspaceArtifact | undefined, close: () => void, slot?: string): ChatWorkspaceArtifact | undefined;
    dispose(): void;
  };
}

const attentionBadges = {
  needs_approval: { label: 'Needs Approval', tone: 'success' },
  needs_reply: { label: 'Needs Reply', tone: 'info' },
  needs_review: { label: 'Needs Review', tone: 'warning' },
} as const satisfies Record<ChatAttentionKind, {label: string; tone: 'success'|'info'|'warning'}>;
const attentionKinds = Object.keys(attentionBadges) as ChatAttentionKind[];
const inboxFilters = [
  { value: 'all', label: 'All conversations' },
  ...attentionKinds.map(value => ({ value, label: attentionBadges[value].label })),
];

export function mountLiveChat(root: HTMLElement, props: ChatOptions, host: Host) {
  const lifetime = new AbortController();
  const { artifactRenderers } = host;
  let selectedId: string | null = null;
  let pending = false;
  let refreshView = false;
  function invalidate(refresh = true) {
    refreshView ||= refresh;
    if (pending || lifetime.signal.aborted) return;
    pending = true;
    queueMicrotask(() => {
      pending = false;
      if (lifetime.signal.aborted) return;
      if (refreshView) {
        refreshView = false;
        if (referenceSelection && referenceSelection.conversation !== chat.active) closeReference();
        sentFiles.sync(chat.active);
        view?.refresh();
        updateAgentPickerLayout?.();
        const id = chat.active?.persisted ? chat.active.id : null;
        if (id !== selectedId) {
          selectedId = id;
          host.conversationChange(id);
        }
      }
      if (!attachmentUploadOpen()) ui.attachmentTarget = null;
      if (!visibleGoal()) { ui.goalTarget = null; ui.goalOpen = false; }
      host.changed();
    });
  }
  const nextTick = (task?: () => void) => Promise.resolve().then(task);
  const ui = {
    attachmentTarget: null as LiveChatConversation | null,
    attachmentReturn: null as HTMLButtonElement | null,
    messageConfirmation: undefined as { conversation: LiveChatConversation; entry: ChatEntry; action: 'delete' | 'regenerate'; hasLaterMessages: boolean } | undefined,
    messageActionOpener: undefined as HTMLElement | undefined,
    clipboardStatus: '',
    renameOpen: false,
    renameTitle: '',
    renameError: '',
    renameBusy: false,
    renameDiscardOpen: false,
    renameDiscardOrigin: null as HTMLElement | null,
    deleteConversationOpen: false,
    conversationActionToast: '',
    conversationActionReturn: undefined as HTMLElement | undefined,
    goalOpen: false,
    goalTarget: null as { conversation: LiveChatConversation; trigger: HTMLElement | null } | null,
  };
  function setUI(change: Partial<typeof ui>) {
    Object.assign(ui, change);
    invalidate(false);
  }
  let startupPending = true;
  let updateAgentPickerLayout: (() => void) | undefined;
  const files = createLiveChatFiles(props.repository, lifetime.signal, () => invalidate());
  const sentFiles = createSentChatAttachments(props.repository, lifetime.signal, () => invalidate());
  const chat = createLiveChat(props.repository, () => invalidate(), undefined, nextTick, files.hasStagedFiles, {
    sessionContext: () => props.sessionContext,
    defaultAgentId: () => props.defaultAgentId,
  });
  const loadCollection = () => chat.load(false, { selectFirst: !props.inbox });
  const resolveMentionLabel = createChatMentionLabels(lifetime.signal, chat.resolveMentions);
  const createShortcut = navigator.platform.startsWith('Mac') ? 'Meta+J' : 'Control+J';
  let referenceSelection: {
    conversation: LiveChatConversation;
    reference: ConversationReference;
    abort: AbortController;
    artifact: ChatWorkspaceArtifact;
  } | undefined;

  function closeReference() {
    if (!referenceSelection) return;
    referenceSelection.abort.abort();
    referenceSelection = undefined;
    invalidate();
  }

  async function openReference(conversation: LiveChatConversation, reference: ConversationReference) {
    if (!props.repository.readReference) return;
    closeReference();
    const abort = new AbortController();
    const signal = AbortSignal.any([abort.signal, lifetime.signal]);
    const id = 'reference:' + reference.id;
    const identity = { id, title: reference.label, dismissLabel: reference.kind === 'mention' ? 'Close record' : 'Close source' };
    const selection = {
      conversation, reference, abort,
      artifact: { ...identity, status: 'loading', loadingLabel: reference.kind === 'mention' ? 'Loading record…' : 'Loading source…' } as ChatWorkspaceArtifact,
    };
    referenceSelection = selection;
    invalidate();
    try {
      const { title, content } = await chat.readReference(reference, signal);
      if (signal.aborted || chat.active !== conversation) return;
      selection.artifact = {
        ...identity, title, status: 'ready',
        body: reference.kind === 'citation'
          ? { kind: 'prepared', mount: body => mountChatBlocks(body, [{ id, state: 'ready', content: { type: 'text', data: { content } } }]) }
          : { kind: 'file', value: { status: 'ready', kind: 'content', file: { id, key: id, name: title } }, content },
      };
    } catch {
      if (signal.aborted || chat.active !== conversation) return;
      selection.artifact = { ...identity, status: 'error', message: reference.kind === 'mention' ? 'Couldn’t load the mentioned record.' : 'Couldn’t load the cited source.' };
    }
    invalidate();
  }
  const canCreateConversation = () => chat.state.status === 'ready' && Boolean(chat.state.agent);
  chat.setConversationInfoEnabled(props.showConversationInfo === true);

  const sendingAttachments = new WeakMap<LiveChatConversation, symbol>();
  const submittedDrafts = new WeakMap<LiveChatConversation, Set<number>>();
  function queueFeedback() {
    const feedback = chat.active?.queueFeedback;
    return feedback?.tone === 'neutral' ? feedback : undefined;
  }
  function attachmentsSending() {
    const active = chat.active;
    return active !== null && sendingAttachments.has(active);
  }
  function attachmentUploadOpen() {
    const target = ui.attachmentTarget;
    return target !== null && chat.active === target && !chat.state.leaveOpen && files.canAdd(target);
  }

  function openAttachmentUpload(conversation: LiveChatConversation, trigger: HTMLButtonElement) {
    if (chat.active !== conversation || chat.state.leaveOpen || !files.canAdd(conversation)) return;
    setUI({ attachmentReturn: trigger });
    setUI({ attachmentTarget: conversation });
  }

  function attachFiles(selected: readonly File[]) {
    const target = ui.attachmentTarget;
    if (!target || !attachmentUploadOpen()) return;
    setUI({ attachmentTarget: null });
    files.prepare(target, selected);
  }

  const deleteLaterMessagesWarning = 'This permanently deletes the selected message and all later messages.';
  function messageConfirmationCopy() {
    const confirmation = ui.messageConfirmation;
    if (confirmation?.action === 'regenerate') return {
      title: 'Delete later messages?',
      message: deleteLaterMessagesWarning,
      confirm: 'Replace reply and delete later messages',
    };
    return confirmation?.hasLaterMessages ? {
      title: 'Delete messages?',
      message: deleteLaterMessagesWarning,
      confirm: 'Delete messages',
    } : {
      title: 'Delete message?',
      message: 'This permanently deletes the selected message.',
      confirm: 'Delete message',
    };
  }

  let previousRenameTitle = '';
  const renameFormId = host.id + '-rename';
  let renameInput: HTMLInputElement | null = null;

  let renameConversationId: string | undefined;

  let deleteConversationId: string | undefined;
  let conversationActionBusy = false;

  const conversationActionMenuId = host.id + '-actions';
  let conversationActionMenu: MenuElement | undefined;
  const drafts = new WeakMap<LiveChatConversation, { text: string; input?: ComposerDraftInput }>();
  const turnSettings = new WeakMap<LiveChatConversation, {
    model?: string;
    modelChosen?: true;
    reasoning?: { modelId: string; effort: string | null };
  }>();
  const mentionChoices = new WeakMap<LiveChatConversation, {
    agentId: string; available: Map<string, ChatMentionTarget>; accepted: Map<string, ChatMentionTarget>;
  }>();
  let nextMentionKey = 0;
  const mentionSearchError = 'Couldn’t search references. Change the query to try again.';
  const mentionQueries = new WeakMap<LiveChatConversation, AbortController>();
  let mentionTimer: ReturnType<typeof setTimeout> | undefined;
  const mentionSearchCache = new Map<string, { at: number; choices: readonly ChatMentionChoice[] }>();
  const mentionCacheTtlMs = 30_000;
  const hasMentions = new WeakSet<LiveChatConversation>();
  let models: readonly ChatModelChoice[] = [];
  let modelCatalogStatus: 'loading' | 'ready' | 'error' = props.repository.models ? 'loading' : 'ready';
  const buildModelOptions = () => models.map(model => ({
    value: model.id, model: model.id, label: model.name, provider: model.provider, disabled: Boolean(model.disabledReason), disabledReason: model.disabledReason,
  }));
  let modelOptions = buildModelOptions();
  let modelNames = new Map<string, string>();
  let panel: ChatConversationHandle | undefined;
  let view: { slots?: ChatWorkspaceSlots; refresh(): void; refreshAgent(conversation: LiveChatConversation): void; focus(): void; dispose(): void } | undefined;
  let hoveredResponseActions: Element | null = null;
  let prefetchTimer: ReturnType<typeof setTimeout> | undefined;
  let pendingPrefetchId: string | null = null;

  function conversationRowId(node: EventTarget | null): string | null {
    return node instanceof Element ? node.closest('[data-conversation-id]')?.getAttribute('data-conversation-id') ?? null : null;
  }

  function scheduleConversationPrefetch(rawId: string | null) {
    if (!rawId || startupPending) return;
    const serverId = session(rawId)?.id ?? rawId;
    if (serverId === pendingPrefetchId) return;
    pendingPrefetchId = serverId;
    clearTimeout(prefetchTimer);
    prefetchTimer = setTimeout(() => {
      prefetchTimer = undefined;
      if (pendingPrefetchId === serverId) chat.prefetch(serverId);
    }, 100);
  }

  function cancelConversationPrefetch(rawId: string | null) {
    if (!rawId) return;
    const serverId = session(rawId)?.id ?? rawId;
    if (serverId === pendingPrefetchId) {
      pendingPrefetchId = null;
      clearTimeout(prefetchTimer);
      prefetchTimer = undefined;
    }
  }

  function attachConversationListPrefetch(target: HTMLElement) {
    const listShadow = target.querySelector('acorn-conversation-list')?.shadowRoot;
    if (!listShadow) return;
    const onEnter = (event: Event) => { scheduleConversationPrefetch(conversationRowId(event.target)); };
    const onLeave = (event: Event) => {
      const leaving = conversationRowId(event.target);
      const entering = conversationRowId((event as MouseEvent | FocusEvent).relatedTarget);
      if (leaving && leaving !== entering) cancelConversationPrefetch(leaving);
    };
    listShadow.addEventListener('pointerover', onEnter, { signal: lifetime.signal });
    listShadow.addEventListener('pointerout', onLeave, { signal: lifetime.signal });
    listShadow.addEventListener('focusin', onEnter, { signal: lifetime.signal });
    listShadow.addEventListener('focusout', onLeave, { signal: lifetime.signal });
  }

  function revealResponseActions(target: EventTarget | null) {
    const row = target instanceof Element ? target.closest('.acorn-chat-workflow__transcript > li') : null;
    const actionRow = row?.firstElementChild?.localName === 'acorn-main-agent-turn' ? row.nextElementSibling : row;
    const actions = actionRow?.querySelector(':scope > acorn-response-actions') ?? null;
    if (actions === hoveredResponseActions) return;
    hoveredResponseActions?.removeAttribute('data-chat-actions-hovered');
    hoveredResponseActions = actions;
    actions?.setAttribute('data-chat-actions-hovered', '');
  }

  function savedModel(conversation: LiveChatConversation) {
    if (chatTurnAgent(conversation).id !== conversation.agentId) return;

    for (let index = conversation.entries.length - 1; index >= 0; index--) {
      const checkpoint = conversation.entries[index]?.checkpoint;
      if (checkpoint?.type !== 'event' || checkpoint.kind !== 'configuration') continue;
      if (checkpoint.rootAgent) return;
      if (checkpoint.modelId) return checkpoint.modelId;
    }
  }

  function modelSelection(conversation: LiveChatConversation) {
    const settings = turnSettings.get(conversation);
    const chosen = settings?.modelChosen ? settings.model : savedModel(conversation);
    const defaultId = chatTurnAgent(conversation).defaultModel;
    const override = chosen ?? (modelCatalogStatus === 'ready' && !settings?.modelChosen
      ? defaultModelRoute(defaultId, models) : undefined);
    const id = override ?? defaultId;
    const model = models.find(choice => choice.id === id);
    const loadingMessage = modelCatalogStatus === 'loading' ? 'Loading models…' : undefined;
    let disabledReason: string | undefined;
    if (id && props.repository.models) {
      if (loadingMessage) disabledReason = loadingMessage;
      else if (modelCatalogStatus === 'error') disabledReason = 'Model availability could not be verified.';
      else if (!model) disabledReason = 'This model is unavailable in this workspace.';
      else disabledReason = model.disabledReason;
    }
    const reasoningEfforts = disabledReason ? [] : model?.reasoningEfforts ?? [];
    const reasoning = settings?.reasoning;
    const effort = reasoning && reasoning.modelId === id && reasoning.effort !== null && reasoningEfforts.includes(reasoning.effort) ? reasoning.effort : undefined;
    return { id, override, model, disabledReason, loadingMessage, reasoningEfforts, effort };
  }

  function modelChange(conversation: LiveChatConversation, selected: ReturnType<typeof modelSelection>): ChatModelChange | undefined {
    const settings = turnSettings.get(conversation);
    if (!conversation.canSend || (!settings?.modelChosen && !settings?.reasoning) || !selected.model || selected.disabledReason) return;
    const previous = previousTurnModel(conversation.entries);
    const from: ChatTurnModel | undefined = previous ?? (conversation.defaultModel ? { id: conversation.defaultModel } : undefined);
    if (!from) return;
    const current = selected.model;
    const source = models.find(option => option.id === from.id);
    const prior = from.reasoningEffort && source?.reasoningEfforts.includes(from.reasoningEffort)
      ? from.reasoningEffort : undefined;
    const next = settings?.reasoning || from.id !== current.id ? selected.effort : prior;
    const text = configurationCheckpointText(
      { id: from.id, name: source?.name ?? from.id, provider: source?.provider, reasoning: checkpointReasoningLabel(prior) },
      { id: current.id, name: current.name, provider: current.provider, reasoning: checkpointReasoningLabel(next) },
    );
    if (!text) return;
    return { from: { id: from.id, reasoningEffort: prior }, to: { id: current.id, reasoningEffort: next }, text, provider: current.provider };
  }

  async function loadModels() {
    if (!props.repository.models) return;
    modelCatalogStatus = 'loading';
    invalidate();
    try {
      const choices = await props.repository.models(lifetime.signal);
      if (lifetime.signal.aborted) return;
      models = choices;
      modelOptions = buildModelOptions();
      modelNames = new Map(withModelLabels(modelOptions).map(model => [model.value, model.label]));
      modelCatalogStatus = 'ready';
    } catch {
      if (lifetime.signal.aborted) return;
      modelCatalogStatus = 'error';
    }
    invalidate();
  }

  function visibleGoal() {
    return ui.goalTarget?.conversation === chat.active ? ui.goalTarget : null;
  }
  const refreshIcons = () => { if (!lifetime.signal.aborted) view?.refresh(); };
  const agentIcon = (id?: string, name?: string, icon?: string) => props.repository.agentIcon?.(id, name, icon, refreshIcons);
  const pickerIcon = (id: string) => agentIcon(id) ?? tablerIconSource('robot');

  function checkpointRequests(conversation: LiveChatConversation): CheckpointRequests {
    function active(entry: ChatEntry) {
      return chat.active === conversation && !lifetime.signal.aborted && conversation.entries.some(item => item === entry || item.timeline?.some(part => part.kind === 'checkpoint' && part.entry === entry));
    }
    return {
      agentIcon,
      artifact: props.repository.artifact && (entry => {
        if (!active(entry) || entry.checkpoint?.type !== 'event' || entry.checkpoint.action?.kind !== 'artifact') return;
        const { id, artifactType } = entry.checkpoint.action;
        files.closePreview(conversation);
        sentFiles.close(conversation);
        void chat.openArtifact({ id, type: artifactType, state: 'ready', title: 'Artifact' });
      }),
      goal: props.repository.goal && (entry => {
        if (!active(entry)) return;
        const focused = document.activeElement;
        setUI({ goalTarget: { conversation, trigger: focused instanceof HTMLElement ? focused : null } });
        setUI({ goalOpen: true });
      }),
      wikiHref: props.wikiHref,
    };
  }

  const inactiveSessionCache = new WeakMap<LiveChatConversation, { deps: readonly unknown[]; value: ChatWorkspaceConversation }>();
  let questionSetPanel: { requiresLeaveGuard: boolean; requestLeave(proceed: () => void): void } | undefined;
  const questionSetArtifacts = new WeakMap<NonNullable<LiveChatConversation['artifact']>, ChatWorkspaceArtifact>();

  function questionSetArtifact(conversation: LiveChatConversation, artifact: ChatWorkspaceArtifact | undefined): ChatWorkspaceArtifact | undefined {
    const selection = conversation.artifact;
    const draft = selection?.ref.questionSetDraft;
    if (!selection || !draft || !artifact || artifact.status !== 'ready') return artifact;
    const context = props.questionSets;
    const chatLinks = props.repository.questionSets;
    const renderer = props.mountQuestionSet;
    if (!context || !chatLinks || !renderer) return { ...artifact, status: 'error', message: 'Question sets are unavailable in this workspace.', retryable: false };
    const previous = questionSetArtifacts.get(selection);
    if (previous) return previous;
    let projected: ChatWorkspaceArtifact = {
      ...artifact, title: 'Create new question set', status: 'ready',
      body: { kind: 'prepared', mount(element, actions) {
        const name = element.ownerDocument.createElement('div');
        name.slot = 'header-content';
        name.hidden = true;
        actions.before(name);
        const panel = renderer(element, {
          ...context, chatLinks, conversationId: conversation.id, artifactId: selection.ref.id, draft,
          saveScope: props.repository.queueScope?.() ?? undefined,
          panelTargets: { name, actions },
          onTitleChange(title: string) {
            if (projected.title === title) return;
            projected = { ...projected, title };
            questionSetArtifacts.set(selection, projected);
            invalidate();
          },
        });
        questionSetPanel = panel;
        return () => {
          if (questionSetPanel === panel) questionSetPanel = undefined;
          panel.dispose();
          name.remove();
          questionSetArtifacts.delete(selection);
        };
      } },
    };
    questionSetArtifacts.set(selection, projected);
    return projected;
  }
  let timeTick = 0;

  function sameDeps(a: readonly unknown[], b: readonly unknown[]) {
    if (a.length !== b.length) return false;
    for (let index = 0; index < a.length; index++) {
      if (!Object.is(a[index], b[index])) return false;
    }
    return true;
  }

  function snapshot(): ChatWorkspaceState {
    const { nextCursor, loadingMore, loadMoreFailed, status, error } = chat.state;
    const { searching } = chat;
    const sessions = [...chat.conversations.values()].map((conversation): ChatWorkspaceConversation => {
      const isActive = chat.active === conversation;
      const attachments = files.snapshot(conversation);
      const filePreview = files.preview(conversation);
      const sentPreview = sentFiles.preview(conversation);
      const info = chat.conversationInfo(conversation);
      const cacheable = !isActive && !conversation.busy && !conversation.loading && !conversation.revalidating &&
        !conversation.active && !conversation.stopping && !conversation.interrupting && !conversation.messageMutation &&
        !sendingAttachments.has(conversation) && !conversation.queue.length;
      const cacheDeps = cacheable ? [
        chat.conversationVersion(conversation), attachments, filePreview, sentPreview, info,
        turnSettings.get(conversation), chat.chatAgents, hasMentions.has(conversation),
        files.hasStagedFiles(conversation), models, modelCatalogStatus,
        props.showConversationInfo, props.wikiHref, Boolean(props.openAgentLab), props.artifactRenderers, timeTick,
      ] : null;
      if (cacheDeps) {
        const cached = inactiveSessionCache.get(conversation);
        if (cached && sameDeps(cached.deps, cacheDeps)) return cached.value;
      } else {
        inactiveSessionCache.delete(conversation);
      }
      let draft = drafts.get(conversation);
      if (!draft || draft.text !== conversation.draft) {
        draft = {
          text: conversation.draft,
          input: { parts: conversation.draft ? [{ type: 'text', text: conversation.draft }] : [] },
        };
        drafts.set(conversation, draft);
      }
      const selected = modelSelection(conversation);
      const selectedAgent = chatTurnAgent(conversation);
      const catalogAgent = chat.chatAgents.find(agent => agent.id === selectedAgent.id);
      const inheritedEffort = catalogAgent?.defaultReasoningEffort;
      const showInherited = inheritedEffort && !turnSettings.get(conversation)?.reasoning
        && selected.id === catalogAgent.defaultModel && selected.reasoningEfforts.includes(inheritedEffort);
      const selection = conversation.artifact;
      const repository = props.repository;
      function project(selection: ChatArtifactSelection | null, canWrite: boolean, close: () => void, slot?: string, parents: readonly string[] = []): ChatWorkspaceArtifact | undefined {
        const result = artifactRenderers.project(conversation.id, selection, canWrite, projectChatArtifact(selection, canWrite, close), close, slot);
        if (result?.status !== 'ready' || result.body.kind !== 'report' || !repository.artifact) return result;
        const path = [...parents, result.id];
        return { ...result, body: { ...result.body, readError: reason => artifactReadError(reason), async loadArtifact(id, signal) {
          if (path.includes(id)) throw Error('Circular report reference.');
          const value = await retryRead(attempt => chat.readArtifact(conversation, id, attempt), signal);
          if (signal.aborted || value.id !== id || value.generating) throw Error('Artifact unavailable.');
          const ref = { id, title: value.title, type: value.type, state: 'ready' as const };
          const nested = project({ ref, status: 'ready', value }, false, () => {}, [...path, id].join('/'), path);
          if (nested?.status !== 'ready') throw Error('Artifact unavailable.');
          return { ...nested.body, artifactLabel: artifactLabel(value.type) };
        } } };
      }
      const projected = projectConversation(conversation, () => {
        if (chat.active === conversation && conversation.artifact === selection) chat.closeArtifact();
      }, repository.artifact && {
        active: isActive,
        read: (id, signal) => chat.readArtifact(conversation, id, signal),
        project: (selection, canWrite, slot) => project(selection, canWrite, () => {}, slot),
      }, Boolean(repository.dismissAttention), {
        feedback: Boolean(repository.messageFeedback),
        delete: Boolean(repository.deleteFromMessage),
        canReplay: !selected.disabledReason,
        models: repository.selectComparison ? modelOptions : undefined,
        modelCatalog: modelOptions,
        defaultModelId: selected.id,
        testInAgentLab: Boolean(repository.canTestInAgentLab && props.openAgentLab),
        openConversationReferences: Boolean(repository.readReference),
        resolveMentions: Boolean(repository.resolveMentions),
        attachments: entry => sentFiles.items(conversation, entry),
        savedFiles: sentFiles.savedCsvRows(conversation),
      }, checkpointRequests(conversation), project);
      const change = !conversation.busy && !conversation.uncertain ? modelChange(conversation, selected) : undefined;
      const newConversation = !conversation.persisted && !conversation.entries.length;
      const preview = !newConversation && change && change.from.id !== change.to.id && selected.model ? projectCheckpoint({
        id: `${conversation.viewId}:model-change-preview`, kind: 'notice', status: 'pending',
        text: `Next message will use ${modelNames.get(change.to.id) ?? formatModelName(change.to.id)}.`,
        checkpoint: { type: 'event', kind: 'configuration', provider: change.provider, modelId: change.to.id },
      }) : undefined;
      const options = selected.id && !selected.model && selected.disabledReason && !selected.loadingMessage
        ? [...modelOptions, { value: selected.id, model: selected.id, label: selected.id, disabled: true, disabledReason: selected.disabledReason }]
        : modelOptions;
      const blockedReason = projected.availability?.status === 'available' ? selected.disabledReason : undefined;
      const availability = sendingAttachments.has(conversation) && projected.availability?.status === 'available'
        ? { status: 'pending' as const, message: 'Sending the previous message with attachments…' }
        : blockedReason
        ? { status: 'blocked' as const, reason: blockedReason }
        : projected.availability;
      const catalogFailed = conversation.canSend && !conversation.busy && modelCatalogStatus === 'error';
      const modelNotice = catalogFailed
        ? { message: 'Couldn’t load models.', recovery: { label: 'Retry loading models' }, blockedReason }
        : blockedReason && modelCatalogStatus === 'ready' ? {
          message: modelOptions.some(option => !option.disabled)
            ? `${blockedReason} Choose another model.`
            : blockedReason,
          blockedReason,
        }
        : undefined;
      const result: ChatWorkspaceConversation = {
        ...projected, showConversationInfo: props.showConversationInfo, info,
        welcome: newConversation ? {
          heading: props.welcome?.heading ?? 'Hey, welcome back - what can I help you tackle today?',
          promptChips: props.welcome?.promptChips ?? catalogAgent?.promptChips,
        } : undefined,
        notice: projected.notice ?? sentFiles.savedCsvNotice(conversation),
        availability, modelNotice, draft: draft.input,
        artifact: referenceSelection?.conversation === conversation ? referenceSelection.artifact
          : filePreview ?? sentPreview ?? questionSetArtifact(conversation, projected.artifact),
        entries: preview ? [...projected.entries, preview] : projected.entries,
        attachments: attachments && { ...attachments, chooseFiles: (trigger: HTMLButtonElement) => openAttachmentUpload(conversation, trigger) },
        mentions: Boolean(props.repository.mentions && conversation.canSend && selectedAgent.id),
        slashMentions: true,
        agent: agentPicker(conversation, selectedAgent),
        model: conversation.canSend && (options.length || selected.loadingMessage) ? {
          options,
          value: selected.model?.id ?? (selected.disabledReason ? selected.id : undefined) ?? null,
          loadingMessage: selected.loadingMessage,
          reasoningEffortOptions: selected.reasoningEfforts.map(effort => ({ value: effort, label: effortLabel(effort) })),
          reasoningEffort: showInherited ? inheritedEffort : selected.effort ?? null,
        } : undefined,
      };
      if (cacheDeps) inactiveSessionCache.set(conversation, { deps: cacheDeps, value: result });
      return result;
    });
    return {
      scopeKey: props.repository.key,
      listTitle: props.inbox ? 'Inbox' : 'Chats',
      searchPresentation: props.inbox ? 'default' : 'rail',
      listFilter: props.inbox && (props.repository.searchSavedPage||props.repository.listSavedConversations) ? {
        options: inboxFilters,
        value: chat.attentionFilter ?? 'all',
        emptyMessage: chat.attentionFilter ? 'No conversations match this filter.' : undefined,
      } : undefined,
      activeId: chat.active?.viewId ?? null,
      items: chat.visibleConversations().map(conversation => {
        const retained = chat.conversations.get(conversation.id);
        return {
          id: retained?.viewId ?? conversation.id,
          label: conversation.title,
          description: props.inbox ? conversation.agentName : undefined,
          descriptionIcon: props.inbox ? agentIcon(conversation.agentId) : undefined,
          running: Boolean(retained?.busy && !retained.entries.some(entry => entry.interaction?.state === 'open')) ||
            conversation.active && conversation.savedReply?.phase !== 'waiting',
          activityLabel: 'Response in progress',
          badge: conversation.attentionStatus ? attentionBadges[conversation.attentionStatus] : undefined,
        };
      }),
      sessions,
      search: Boolean((props.repository.searchSavedPage||props.repository.listSavedConversations)),
      listQuery: chat.searchQuery,
      listStatus: searching ? chat.searchStatus : status,
      listLoading: searching ? 'Searching saved chats…' : undefined,
      listError: searching ? 'Couldn’t search saved chats.' : error || undefined,
      listRetryLabel: searching ? 'Retry search' : 'Retry loading conversations',
      allowCreate: canCreateConversation(),
      createShortcut,
      loadMore: searching ? chat.searchMore : nextCursor ? loadingMore ? 'pending' : loadMoreFailed ? 'error' : 'available' : undefined,
    };
  }

  function agentPicker(conversation: LiveChatConversation, selected = chatTurnAgent(conversation)) {
    if (!conversation.canSend || (conversation.persisted && !conversation.canSwitchAgent) ||
        !chat.chatAgents.some(agent => agent.id !== selected.id)) return undefined;
    const mentions = hasMentions.has(conversation);
    const attachments = files.hasStagedFiles(conversation);
    const disabledReason = mentions && attachments ? 'Remove mentions and attachments to switch agents.'
      : mentions ? 'Remove mentions to switch agents.'
      : attachments ? 'Remove attachments to switch agents.'
      : canSelectChatAgent(conversation) ? undefined
      : conversation.uncertain ? 'Check the saved response before changing agents.'
      : conversation.loading || conversation.revalidating ? 'Wait for the conversation to load.'
      : 'Wait for the response to finish.';
    const options = chat.chatAgents.map(agent => ({
      value: agent.id, label: agent.name, icon: pickerIcon(agent.id),
      ...(disabledReason && agent.id !== selected.id ? { disabled: true, disabledReason } : {}),
    }));
    if (!options.some(option => option.value === selected.id)) {
      options.unshift({ value: selected.id, label: selected.name, icon: pickerIcon(selected.id), disabled: true });
    }
    return { options, value: selected.id };
  }

  function session(viewId: string) {
    return [...chat.conversations.values()].find(conversation => conversation.viewId === viewId);
  }

  function text(draft: ComposerDraftInput) {
    return draft.parts.map(part => part.type === 'text' ? part.text : part.label).join('');
  }

  function setComposerDraft(conversation: LiveChatConversation, draft: ComposerDraftInput, input = drafts.get(conversation)?.input) {
    const value = text(draft);
    const mentions = draft.parts.some(part => part.type === 'mention');
    const mentionsChanged = mentions !== hasMentions.has(conversation);
    const presenceChanged = Boolean(value.trim()) !== Boolean(conversation.draft.trim());
    if (mentions) hasMentions.add(conversation);
    else hasMentions.delete(conversation);
    drafts.set(conversation, { text: value, input });
    chat.setDraft(value, conversation.viewId);
    if (presenceChanged) { updateConversationActionMenu(); invalidate(false); }
    if (mentionsChanged) void nextTick(() => view?.refreshAgent(conversation));
  }

  async function shareMessage(conversation: LiveChatConversation, message: string, share: boolean) {
    setUI({ clipboardStatus: '' });
    try {
      if (share && navigator.share) {
        try {
          await navigator.share({ text: message });
          return;
        } catch (error) {
          if (error instanceof DOMException && error.name === 'AbortError') return;
        }
      }
      await navigator.clipboard.writeText(message);
      if (!lifetime.signal.aborted && chat.active === conversation) setUI({ clipboardStatus: 'Message copied.' });
    } catch {
      if (!lifetime.signal.aborted && chat.active === conversation) setUI({ clipboardStatus: 'Couldn’t copy the message.' });
    }
  }

  function replayMessage(conversation: LiveChatConversation, entry: ChatEntry, regenerate = false) {
    const saved = entry.savedMessage;
    const model = modelSelection(conversation);
    if (!saved || model.disabledReason || !canChangeChatHistory(conversation)) return;
    void chat.send(saved.replayText ?? entry.text, regenerate ? entry.id : undefined, undefined, {
      model: model.override,
      reasoningEffort: model.effort,
      turnModel: model.id ? { id: model.id, reasoningEffort: model.effort } : undefined,
      modelChange: modelChange(conversation, model),
      attachmentIds: saved.attachmentIds,
      attachments: entry.attachments?.filter(file => saved.attachmentIds?.includes(file.id)),
      mentions: saved.mentions,
      knowledgeBases: saved.knowledgeBases,
    }, undefined, true);
  }

  function confirmMessageAction(confirmed: boolean) {
    const target = ui.messageConfirmation;
    setUI({ messageConfirmation: undefined });
    if (!confirmed || !target || chat.active !== target.conversation ||
        !target.conversation.entries.includes(target.entry) || !canChangeChatHistory(target.conversation)) return;
    if (target.action === 'delete') void chat.changeSavedMessage(target.entry.id, { delete: true });
    else {
      const prompt = responsePrompt(target.conversation, target.entry);
      if (prompt) replayMessage(target.conversation, prompt, true);
    }
  }

  function hasLaterMessages(conversation: LiveChatConversation, entry: ChatEntry) {
    return conversation.entries.slice(conversation.entries.indexOf(entry) + 1)
      .some(item => item.kind === 'user' || item.kind === 'assistant');
  }

  function openMessageConfirmation(target: NonNullable<typeof ui.messageConfirmation>) {
    const focused = document.activeElement;
    setUI({ messageActionOpener: focused instanceof HTMLElement && root?.contains(focused) ? focused : undefined });
    setUI({ messageConfirmation: target });
  }

  function request(intent: ChatWorkspaceRequest, confirmed = false) {
    if (props.focused && !chat.active && intent.type === 'recover' && chat.state.status === 'error') {
      void initializeFocusedChat();
      return;
    }
    const active = chat.active;
    if ('conversationId' in intent && !['select', 'draft', 'resolve-mention'].includes(intent.type) && active?.viewId !== intent.conversationId) return;
    const draftIndex = active?.artifact?.ref.questionSetDraft
      ? active.entries.findIndex(entry => entry.artifacts?.some(ref => ref.id === active.artifact?.ref.id))
      : undefined;
    const changesEarlierMessage = draftIndex !== undefined && draftIndex >= 0 && active?.entries.some((entry, index) => index <= draftIndex && (
      intent.type === 'timeline-action' && intent.action.actionId === 'delete' && entry.kind === 'user' && entry.id === intent.action.invocationId ||
      intent.type === 'response-action' && intent.detail.actionId === 'regenerate' && responseActionId(entry) === intent.detail.responseId
    ));
    const replacesArtifact = ['select', 'return', 'create', 'inspect-attachment', 'open-attention', 'close-artifact', 'open-reference'].includes(intent.type) ||
      (intent.type === 'timeline-action' && ['open-artifact', 'open-attachment'].includes(intent.action.actionId)) || changesEarlierMessage;
    if (!confirmed && replacesArtifact && questionSetPanel?.requiresLeaveGuard) {
      questionSetPanel.requestLeave(() => request(intent, true));
      return;
    }
    if (replacesArtifact && intent.type !== 'close-artifact') closeReference();
    switch (intent.type) {
      case 'select':
        clearTimeout(mentionTimer);
        mentionTimer = undefined;
        if (active) mentionQueries.get(active)?.abort();
        void chat.open(session(intent.conversationId)?.id ?? intent.conversationId);
        break;
      case 'return':
        clearTimeout(mentionTimer);
        mentionTimer = undefined;
        if (active) mentionQueries.get(active)?.abort();
        chat.returnToList();
        break;
      case 'conversation-info': chat.requestConversationInfo(intent.action); break;
      case 'create':
        if (!canCreateConversation() || chat.state.leaveOpen || ui.messageConfirmation || attachmentUploadOpen()) break;
        clearTimeout(mentionTimer);
        mentionTimer = undefined;
        if (active) mentionQueries.get(active)?.abort();
        chat.newConversation();
        void nextTick(() => view?.focus());
        break;
      case 'search': void chat.searchConversations(intent.query, chat.attentionFilter); break;
      case 'filter':
        void chat.searchConversations(chat.searchQuery, attentionKinds.find(kind => kind === intent.value));

        view?.refresh();
        break;
      case 'retry-list':
        if (chat.searching) void chat.loadSearch();
        else void loadCollection();
        break;
      case 'load-more': void (chat.searching?chat.loadSearch(true):chat.load(true)); break;
      case 'recover':
        if (!active || active.error || active.uncertain || !sentFiles.retrySavedCsv(active)) void chat.recover();
        break;
      case 'retry-models':
        if (modelCatalogStatus === 'error') void loadModels();
        break;
      case 'stop': void chat.stop(); break;
      case 'draft': {
        const conversation = session(intent.conversationId);
        if (!conversation) break;
        const selection = mentionChoices.get(conversation);
        if (selection && intent.change.reason === 'mention') {
          for (const part of intent.change.draft.parts) {
            if (part.type !== 'mention') continue;
            const target = selection.available.get(part.value);
            if (target) selection.accepted.set(part.value, target);
          }
        }
        setComposerDraft(conversation, intent.change.draft);
        break;
      }
      case 'send': {
        if (!active || sendingAttachments.has(active)) break;
        const model = modelSelection(active);
        if (model.disabledReason) break;
        const draft = intent.submission.draft;
        const agentId = chatTurnAgent(active).id;
        const attachments = files.accepted(active);
        const stagedIds = attachments.map(file => file.id);
        if (draft.attachments.some(file => !file.ready || !stagedIds.includes(file.id)) ||
            stagedIds.length !== draft.attachments.length) break;
        const selection = mentionChoices.get(active);
        const references = selection?.agentId === agentId ? selection.accepted : undefined;
        const selectedMentions = draft.parts.flatMap(part => part.type === 'mention' ? [references?.get(part.value)] : []);
        if (selectedMentions.some(reference => reference === undefined)) break;
        const attachmentIds = new Set(stagedIds);
        const knowledgeBases = new Set<string>();
        const mentions: ChatMentionReference[] = [];
        for (const target of selectedMentions) {
          if (!target) continue;
          if (target.kind === 'attachment') attachmentIds.add(target.id);
          else if (target.kind === 'knowledge-base') knowledgeBases.add(target.id);
          else mentions.push(target.reference);
        }
        const draftRevision = draft.revision;
        const submitted = submittedDrafts.get(active) ?? new Set<number>();
        if (submitted.has(draftRevision)) break;
        submitted.add(draftRevision);
        submittedDrafts.set(active, submitted);
        const attachmentSubmission = Symbol();
        const finishAttachments = () => {
          if (sendingAttachments.get(active) === attachmentSubmission && sendingAttachments.delete(active)) invalidate();
        };
        let draftCleared = false;
        void chat.submit(submittedChatPrompt(draft.parts, references), {
          model: model.override, reasoningEffort: model.effort,
          turnModel: model.id ? { id: model.id, reasoningEffort: model.effort } : undefined,
          modelChange: modelChange(active, model), attachmentIds: [...attachmentIds], attachments, mentions, knowledgeBases: [...knowledgeBases],
        }, () => {
          if (!draftCleared) intent.acknowledge();
          finishAttachments();
          files.clear(active, stagedIds);
        }, messageId => {
          if (stagedIds.length) {
            sendingAttachments.set(active, attachmentSubmission);
            files.closePreview(active);
          }
          intent.anchorSubmittedMessage(messageId);
          draftCleared = intent.acknowledge();
          if (!draftCleared) return;
          view?.focus();
          return () => {
            if (!active.draft) setComposerDraft(active, draft, { parts: draft.parts });
          };
        }, intent.submission.mode === 'interrupt').finally(() => {
          submitted.delete(draftRevision);
          finishAttachments();
        });
        break;
      }
      case 'attach-files':
        if (active) files.prepare(active, intent.selection.files);
        break;
      case 'attachment-action': {
        if (!active) break;
        const focused = root?.ownerDocument.activeElement;
        const picker = intent.action.action === 'remove' && focused && root?.contains(focused)
          ? focused.closest('acorn-attachment-picker') : null;
        files.action(active, intent.action);
        if (picker && !files.hasStagedFiles(active)) {
          picker.closest('acorn-composer')?.querySelector<HTMLElement>('[data-acorn-composer-editor]')
            ?.focus({ preventScroll: true });
        }
        break;
      }
      case 'inspect-attachment':
        if (active) {
          sentFiles.close(active);
          if (active.artifact) chat.closeArtifact();
          files.inspect(active, intent.attachment.id);
        }
        break;
      case 'search-mentions': {
        if (!active?.canSend || !props.repository.mentions) break;
        clearTimeout(mentionTimer);
        mentionTimer = undefined;
        mentionQueries.get(active)?.abort();
        const query = new AbortController();
        mentionQueries.set(active, query);
        const signal = AbortSignal.any([query.signal, lifetime.signal, ...(intent.signal ? [intent.signal] : [])]);
        const agentId = chatTurnAgent(active).id;
        const current = () => !signal.aborted && chat.active === active && chatTurnAgent(active).id === agentId;
        const previous = mentionChoices.get(active);
        const accepted = previous?.agentId === agentId ? previous.accepted : new Map<string, ChatMentionTarget>();
        const keys = new Map<string, string>();
        const publish = (choices: readonly ChatMentionChoice[], pending = false, partial = false) => {
          if (!current()) return;
          const available = new Map<string, ChatMentionTarget>();
          const options = choices.flatMap(({ value, label, description, group, target }) => {
            const key = keys.get(value) ?? String(++nextMentionKey);
            keys.set(value, key);
            if (available.has(key)) return [];
            available.set(key, target);
            return [{ value: key, label, description, group }];
          });
          mentionChoices.set(active, { agentId, available, accepted });
          intent.publish({
            options,
            status: partial && !options.length ? 'error' : 'ready',
            message: pending ? 'Searching more sources…' : partial ? options.length ? 'Some sources couldn’t be searched.' : mentionSearchError : undefined,
          });
        };
        const cacheKey = JSON.stringify([props.repository.key, agentId, intent.trigger, intent.query]);
        const cached = mentionSearchCache.get(cacheKey);
        if (cached && Date.now() - cached.at < mentionCacheTtlMs) {
          queueMicrotask(() => publish(cached.choices));
          break;
        }
        const progress = intent.trigger === '/' ? (choices: readonly ChatMentionChoice[]) => publish(choices, true) : undefined;
        const runSearch = () => void props.repository.mentions!(agentId, intent.query, signal, intent.trigger, progress).then(result => {
          if (!current()) return;
          const { choices, partial } = "choices" in result ? result : { choices: result, partial: false };
          if (!partial) {
            mentionSearchCache.delete(cacheKey);
            mentionSearchCache.set(cacheKey, { at: Date.now(), choices });
            const oldest = mentionSearchCache.keys().next().value;
            if (mentionSearchCache.size > 50 && oldest !== undefined) mentionSearchCache.delete(oldest);
          }
          publish(choices, false, partial);
        }).catch(() => {
          if (current()) intent.publish({ options: [], status: 'error', message: mentionSearchError });
        });
        if (!intent.query) runSearch();
        else mentionTimer = setTimeout(() => { mentionTimer = undefined; runSearch(); }, 120);
        break;
      }
      case 'select-agent': {
        if (!intent.value || !active || hasMentions.has(active)) break;
        const previousModel = modelSelection(active).id;
        if (!chat.selectAgent(intent.value)) break;
        clearTimeout(mentionTimer);
        mentionTimer = undefined;
        mentionQueries.get(active)?.abort();
        const settings = turnSettings.get(active);
        if (settings?.reasoning && modelSelection(active).id !== previousModel) {
          turnSettings.set(active, { ...settings, reasoning: undefined });
        }
        view?.refresh();
        break;
      }
      case 'select-model':
        if (active?.canSend && (intent.value === null || models.some(model => model.id === intent.value && !model.disabledReason))) {
          turnSettings.set(active, { model: intent.value ?? undefined, modelChosen: true });
          invalidate();
          view?.refresh();
        }
        break;
      case 'select-reasoning-effort': {
        if (!active?.canSend) break;
        const settings = turnSettings.get(active);
        const model = modelSelection(active);
        const effort = intent.value;
        if (effort !== null && !model.reasoningEfforts.includes(effort)) break;
        turnSettings.set(active, {
          ...settings,
          reasoning: model.id ? { modelId: model.id, effort } : undefined,
        });
        invalidate();
        view?.refresh();
        break;
      }
      case 'approval':
        if (intent.action === 'approve' || intent.action === 'deny') {
          void chat.respondToInteraction(intent.requestId, { type: 'approval', decision: intent.action === 'approve' ? 'approved' : 'denied' });
        }
        break;
      case 'question': {
        const question = active?.entries.find(entry => entry.id === intent.requestId)?.interaction;
        if (question?.type !== 'question') break;
        const answers = intent.action === 'skip' ? {} : chatQuestionAnswers(intent.detail.answers, question.questions);
        if (intent.action === 'skip' || Object.keys(answers).length) void chat.respondToInteraction(intent.requestId, { type: 'question', answers });
        break;
      }
      case 'dismiss-attention': void chat.dismissAttention({ kind: 'banner', markerIds: intent.markerIds }); break;
      case 'check-attention': void chat.checkAttention(); break;
      case 'open-attention':
        if (active) {
          files.closePreview(active);
          sentFiles.close(active);
          void chat.openAttentionArtifact(intent.markerId);
        }
        break;
      case 'response-action': {
        const entry = active?.entries.find(item => responseActionId(item) === intent.detail.responseId);
        if (!active || entry?.kind !== 'assistant' || entry.status !== 'completed' || !entry.savedMessage) break;
        if (intent.detail.actionId === 'copy' && entry.text.trim()) void shareMessage(active, entry.text, false);
        if (intent.detail.actionId === 'test-in-agent-lab') {
          const prompt = responsePrompt(active, entry);
          if (props.repository.canTestInAgentLab && active.persisted && active.agentId && canChangeChatHistory(active) &&
              prompt && entry.savedMessage.feedbackAvailable !== false) {
            props.openAgentLab?.({
              source_conversation_id: active.id,
              source_assistant_part_id: entry.id,
              source_user_part_id: prompt.id,
              source_agent_id: active.agentId,
            });
          }
          break;
        }
        if (intent.detail.actionId !== 'regenerate' || !canChangeChatHistory(active)) break;
        const prompt = responsePrompt(active, entry);
        if (!prompt) break;
        if (hasLaterMessages(active, entry)) {
          openMessageConfirmation({ conversation: active, entry, action: 'regenerate', hasLaterMessages: true });
        }
        else replayMessage(active, prompt, true);
        break;
      }
      case 'generate-comparison': {
        if (!active || !props.repository.selectComparison || !canChangeChatHistory(active)) break;
        const { responseId, variants } = intent.detail;
        const source = active.entries.find(entry => entry.kind === 'assistant' && entry.status === 'completed' &&
          entry.savedMessage && responseActionId(entry) === responseId);
        const prompt = source && responsePrompt(active, source);
        const saved = prompt?.savedMessage;
        const model = modelSelection(active);
        if (!prompt || !saved || model.disabledReason || variants.some(variant =>
          !Number.isFinite(variant.temperature) || variant.temperature < 0 || variant.temperature > 2 ||
          variant.modelId && !models.some(choice => choice.id === variant.modelId && !choice.disabledReason))) break;
        const baseModel = saved.replayModel ?? model.override;
        const defaultModel = baseModel ?? model.id;
        const asVariant = (variant: typeof variants[number]) => ({
          ...(variant.modelId ? { model: variant.modelId } : {}), temperature: variant.temperature,
        });
        void chat.send(saved.replayText ?? prompt.text, undefined, undefined, {
          model: baseModel,
          turnModel: defaultModel ? { id: defaultModel } : undefined,
          attachmentIds: saved.attachmentIds, mentions: saved.mentions, knowledgeBases: saved.knowledgeBases,
          responseVariants: [asVariant(variants[0]), asVariant(variants[1])],
        }, undefined, true);
        break;
      }
      case 'select-variant':
        void chat.selectComparison(intent.detail.groupId, intent.detail.variantId).then(result => {
          if (!result?.model || lifetime.signal.aborted) return;
          turnSettings.set(result.conversation, { model: result.model, modelChosen: true });
          invalidate();
        });
        break;
      case 'response-feedback': {
        const entry = active?.entries.find(item => responseActionId(item) === intent.detail.responseId);
        if (entry) {
          const { value } = intent.detail;
          void chat.changeSavedMessage(entry.id, { feedback: value === 'positive' ? 'thumbs_up' : value === 'negative' ? 'thumbs_down' : null });
        }
        break;
      }
      case 'timeline-action': {
        if (active && intent.action.actionId === 'retry') {
          const failed = active.entries.find(item => item.id === intent.action.invocationId);
          if (!active.canSend || failed?.status !== 'failed' || !failed.canRetry) break;
          const prompt = responsePrompt(active, failed);
          if (prompt) replayMessage(active, prompt);
          break;
        }
        if (intent.action.actionId === 'cancel' || intent.action.actionId === 'retry-stop') {
          void chat.stopBackground(intent.action.invocationId);
          break;
        }
        if (intent.action.actionId === 'open-attachment' && active && intent.action.recordId) {
          const focused = document.activeElement;
          if (sentFiles.open(active, intent.action.invocationId, intent.action.recordId, focused instanceof HTMLElement ? focused : undefined)) {
            files.closePreview(active);
            if (active.artifact) chat.closeArtifact();
          }
          break;
        }
        if (intent.action.actionId === 'dismiss-attention' && intent.action.recordId) {
          const marker = artifactAttention(active?.attentionMarkers, intent.action.recordId);
          if (marker) void chat.dismissAttention({ kind: 'artifact', markerIds: [marker.id] });
          break;
        }
        if (active && ['replay', 'share', 'delete'].includes(intent.action.actionId)) {
          const queued = active.queue.find(item => item.id === intent.action.invocationId);
          if (queued) {
            if (intent.action.actionId === 'replay') void chat.replayQueued(queued.id);
            else if (intent.action.actionId === 'share' && active.canSend && queued.text.trim()) void shareMessage(active, queued.text, true);
            break;
          }
          const entry = active.entries.find(item => item.kind === 'user' && item.id === intent.action.invocationId);
          if (!entry?.savedMessage || !active.canSend) break;
          if (intent.action.actionId === 'share' && entry.text.trim()) void shareMessage(active, entry.text, true);
          if (!canChangeChatHistory(active)) break;
          if (intent.action.actionId === 'replay') replayMessage(active, entry);
          if (intent.action.actionId === 'delete' && props.repository.deleteFromMessage) {
            openMessageConfirmation({
              conversation: active, entry, action: 'delete', hasLaterMessages: hasLaterMessages(active, entry),
            });
          }
          break;
        }
        if (intent.action.actionId !== 'open-artifact') break;
        const { invocationId, recordId } = intent.action;
        const focused = document.activeElement;
        if (active && sentFiles.openSavedCsv(active, invocationId, recordId, focused instanceof HTMLElement ? focused : undefined)) {
          files.closePreview(active);
          if (active.artifact) chat.closeArtifact();
          break;
        }
        const occurrence = active?.entries.find(entry => (entry.viewId ?? entry.id) + ':' + recordId === invocationId);
        const artifact = occurrence?.artifacts?.find(ref => ref.id === recordId) ??
          active?.entries.flatMap(entry => entry.artifacts ?? []).reverse().find(ref => ref.id === recordId);
        if (artifact && active) {
          files.closePreview(active);
          sentFiles.close(active);
          void chat.openArtifact(artifact);
        }
        break;
      }
      case 'resolve-mention':
        if (session(intent.conversationId)) resolveMentionLabel(intent.reference, intent.publish);
        break;
      case 'open-reference': {
        if (!active) break;
        files.closePreview(active);
        sentFiles.close(active);
        if (active.artifact) chat.closeArtifact();
        void openReference(active, intent.reference);
        break;
      }
      case 'close-artifact': {
        if (referenceSelection?.artifact.id === intent.artifactId) {
          closeReference();
          break;
        }
        if (!active || files.closePreview(active)) break;
        const closed = sentFiles.close(active);
        if (!closed) chat.closeArtifact();
        else void nextTick(() => {
          if (chat.active === active) closed.opener?.focus({ preventScroll: true });
        });
        break;
      }
      case 'retry-artifact':
        if (active && referenceSelection?.artifact.id === intent.artifactId) void openReference(active, referenceSelection.reference);
        else if (active?.artifact?.ref.id === intent.artifactId) void chat.openArtifact(active.artifact.ref);
        break;
    }
  }

  function createFromShortcut(event: KeyboardEvent) {
    const modifier = createShortcut === 'Meta+J' ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
    if (!modifier || event.key.toLowerCase() !== 'j' || event.altKey || event.shiftKey || event.isComposing || event.defaultPrevented) return;
    if (startupPending || !canCreateConversation() || chat.state.leaveOpen || ui.messageConfirmation || attachmentUploadOpen()) return;
    if (event.composedPath().some(node => node instanceof Element && node.matches('dialog[open], [role="dialog"], [role="alertdialog"]'))) return;
    event.preventDefault();
    if (!event.repeat) request({ type: 'create' });
  }

  function conversationActionReason(conversation: LiveChatConversation | null, action: string) {
    if (!conversation?.canSend) return 'You don’t have permission to change this conversation.';
    if (conversationActionBusy) return 'Another conversation action is in progress.';
    if (!canChangeChatHistory(conversation)) return action === 'rename'
      ? 'Wait for the current response to finish before renaming.'
      : 'Wait for the current response to finish before archiving or deleting.';
    if (action === 'rename') return null;
    if (conversation.draft.trim() || files.hasStagedFiles(conversation)) return 'Send or remove unsent message content before archiving or deleting.';
    return null;
  }

  function updateConversationActionMenu() {
    const menu = conversationActionMenu;
    if (!menu) return;
    const conversation = chat.active;
    menu.hidden = !conversation?.persisted || (menu.slot === 'actions' && Boolean(props.hideHeader));
    menu.dataset.conversationId = conversation?.id ?? '';
    for (const item of menu.querySelectorAll<MenuItemElement>('acorn-menu-item')) {
      const supported = item.value === 'rename' ? Boolean(props.repository.renameConversation)
        : item.value === 'archive' ? Boolean(props.repository.archiveConversation)
        : Boolean(props.repository.deleteConversation);
      const reason = supported ? conversationActionReason(conversation, item.value) : 'This action is not available in this chat.';
      item.disabled = Boolean(reason);
      const reasonNode = item.querySelector<HTMLElement>('[data-acorn-row-reason]');
      if (reasonNode) {
        reasonNode.textContent = reason ?? '';
        reasonNode.hidden = !reason;
        if (reason) item.setAttribute('aria-describedby', reasonNode.id);
        else item.removeAttribute('aria-describedby');
      }
    }
  }

  function mountConversationActionMenu(host: HTMLElement, slot: 'actions' | 'conversation-actions') {
    registerMenu();
    registerMenuItem();
    const doc = host.ownerDocument;
    const menu = doc.createElement('acorn-menu') as MenuElement;
    menu.slot = slot;
    menu.label = 'Conversation actions';
    menu.placement = 'bottom-end';
    menu.dataset.acornChatConversationActions = '';
    const wrapper = doc.createElement('acorn-button');
    wrapper.setAttribute('variant', 'ghost');
    wrapper.setAttribute('size', 'icon-sm');
    const trigger = doc.createElement('button');
    trigger.type = 'button';
    trigger.dataset.acornMenuTrigger = '';
    trigger.setAttribute('aria-label', 'Conversation actions');
    trigger.title = 'Conversation actions';
    const icon = renderTablerIcon('dots', doc);
    icon.setAttribute('data-acorn-button-icon', 'start');
    trigger.append(icon);
    wrapper.append(trigger);
    const content = doc.createElement('div');
    content.dataset.acornMenuContent = '';
    const actions = [
      ['rename', 'Rename conversation', 'pencil'],
      ['archive', 'Archive conversation', 'archive'],
      ['delete', 'Delete conversation', 'trash'],
    ] as const;
    for (const [index, [value, label, iconName]] of actions.entries()) {
      if (value === 'delete') content.append(doc.createElement('hr'));
      const item = doc.createElement('acorn-menu-item') as MenuItemElement;
      item.value = value;
      item.setAttribute('aria-label', label);
      if (value === 'delete') item.destructive = true;
      const iconHost = doc.createElement('span');
      iconHost.dataset.acornRowIcon = '';
      iconHost.append(renderTablerIcon(iconName, doc));
      const copy = doc.createElement('span');
      copy.dataset.acornRowCopy = '';
      const labelNode = doc.createElement('span');
      labelNode.dataset.acornRowLabel = '';
      labelNode.textContent = label;
      const reasonNode = doc.createElement('span');
      reasonNode.id = `${conversationActionMenuId}-reason-${index}`;
      reasonNode.dataset.acornRowReason = '';
      reasonNode.hidden = true;
      copy.append(labelNode, reasonNode);
      item.append(iconHost, copy);
      content.append(item);
    }
    menu.append(wrapper, content);
    menu.addEventListener('menu-select', event => {
      const detail = (event as CustomEvent<{ value: string }>).detail;
      const id = menu.dataset.conversationId;
      if (!id || chat.active?.id !== id) return;
      setUI({ conversationActionReturn: trigger });
      if (detail.value === 'rename') {
        const conversation = chat.active;
        if (conversationActionReason(conversation, 'rename') || !props.repository.renameConversation) return;
        renameConversationId = id;
        setUI({ renameTitle: conversation.title });
        previousRenameTitle = conversation.title;
        setUI({ renameError: '' });
        setUI({ renameOpen: true });
      } else if (detail.value === 'archive') {
        void archiveConversation(id);
      } else if (detail.value === 'delete') {
        if (conversationActionReason(chat.active, 'delete') || !props.repository.deleteConversation) return;
        deleteConversationId = id;
        setUI({ deleteConversationOpen: true });
      }
    }, { signal: lifetime.signal });
    host.append(menu);
    conversationActionMenu = menu;
    updateConversationActionMenu();
  }

  function showConversationActionToast(message: string) {
    setUI({ conversationActionToast: message });
    clearTimeout(actionToastTimer);
    actionToastTimer = setTimeout(() => { setUI({ conversationActionToast: '' }); }, 4500);
  }

  function artifactFeedback(event: Event) {
    if (event.defaultPrevented) return;
    event.preventDefault();
    showConversationActionToast((event as CustomEvent<{ message: string }>).detail.message);
  }

  root.addEventListener('acorn-artifact-action-feedback', artifactFeedback, { signal: lifetime.signal });
  props.artifactSplit?.addEventListener('acorn-artifact-action-feedback', artifactFeedback, { signal: lifetime.signal });

  let actionToastTimer: ReturnType<typeof setTimeout> | undefined;

  function closeRenameDialog() {
    setUI({ renameOpen: false });
    renameConversationId = undefined;
    setUI({ renameError: '' });
  }

  function requestRenameClose() {
    if (!ui.renameOpen || ui.renameBusy || ui.renameDiscardOpen) return;
    if (ui.renameTitle.trim() === previousRenameTitle.trim()) {
      closeRenameDialog();
      return;
    }
    setUI({ renameDiscardOrigin: document.activeElement instanceof HTMLElement ? document.activeElement : renameInput });
    setUI({ renameDiscardOpen: true });
  }

  async function decideRenameDiscard(discard: boolean) {
    setUI({ renameDiscardOpen: false });
    if (!discard) return;
    await nextTick();
    closeRenameDialog();
  }

  async function saveConversationTitle() {
    const id = renameConversationId;
    const title = ui.renameTitle.trim();
    if (!id || !title || ui.renameBusy || !props.repository.renameConversation) return;
    setUI({ renameBusy: true });
    conversationActionBusy = true;
    updateConversationActionMenu();
    try {
      await props.repository.renameConversation(id, title, lifetime.signal);
      const session = chat.conversations.get(id);
      if (session) session.title = title;
      const summary = chat.state.conversations.find(item => item.id === id);
      if (summary) summary.title = title;
      const { searchQuery, attentionFilter } = chat;
      if (chat.searching) {
        chat.searchConversations('');
        void chat.searchConversations(searchQuery, attentionFilter);
      }
      invalidate();
      closeRenameDialog();
      showConversationActionToast('Conversation renamed.');
    } catch {
      if (!lifetime.signal.aborted) setUI({ renameError: 'Couldn’t rename this conversation. Try again.' });
    } finally {
      setUI({ renameBusy: false });
      conversationActionBusy = false;
      updateConversationActionMenu();
    }
  }

  async function refreshAfterConversationRemoval() {
    if (props.focused) {
      chat.returnToList();
      chat.newConversation();
      await nextTick();
      view?.focus();
      return true;
    }
    chat.searchConversations('');
    chat.returnToList();
    await loadCollection();
    if (chat.state.status !== 'ready') return false;
    if (!props.inbox && !chat.active && chat.state.conversations.length === 0) chat.newConversation();
    await nextTick();
    root?.focus();
    return true;
  }

  async function archiveConversation(id: string) {
    if (!props.repository.archiveConversation || conversationActionReason(chat.active, 'archive') || chat.active?.id !== id) return;
    conversationActionBusy = true;
    updateConversationActionMenu();
    try {
      await props.repository.archiveConversation(id, lifetime.signal);
      const refreshed = await refreshAfterConversationRemoval();
      showConversationActionToast(refreshed ? 'Conversation archived.' : 'Conversation archived, but the chat list could not refresh.');
    } catch {
      if (!lifetime.signal.aborted) showConversationActionToast('Couldn’t archive this conversation. Try again.');
    } finally {
      conversationActionBusy = false;
      updateConversationActionMenu();
    }
  }

  async function confirmDeleteConversation(confirm: boolean) {
    const id = deleteConversationId;
    setUI({ deleteConversationOpen: false });
    deleteConversationId = undefined;
    if (!confirm || !id || !props.repository.deleteConversation || conversationActionReason(chat.active, 'delete') || chat.active?.id !== id) return;
    conversationActionBusy = true;
    updateConversationActionMenu();
    try {
      await props.repository.deleteConversation(id, lifetime.signal);
      const refreshed = await refreshAfterConversationRemoval();
      showConversationActionToast(refreshed ? 'Conversation deleted.' : 'Conversation deleted, but the chat list could not refresh.');
    } catch {
      if (!lifetime.signal.aborted) showConversationActionToast('Couldn’t delete this conversation. Try again.');
    } finally {
      conversationActionBusy = false;
      updateConversationActionMenu();
    }
  }

  async function initializeFocusedChat() {
    await chat.load(false, { history: false });
    if (!lifetime.signal.aborted && chat.state.status === 'ready' && !chat.active) chat.newConversation();
  }

  function conversationSnapshot(state: ChatWorkspaceState, id: string): ChatWorkspaceConversation {
    const error = chat.state.error;
    return state.sessions.find(session => session.id === id) ?? {
      id,
      title: props.focused ? 'New conversation' : 'Conversation',
      entries: [],
      readOnly: true,
      notice: error ? { message: error, ...(props.focused && { recovery: { label: 'Retry loading chat agents' } }) } : undefined,
      timelineProgress: error ? undefined : { message: 'Loading conversation…', working: true, centered: true },
    };
  }

  function mountLive(state: ChatWorkspaceState, request: (intent: ChatWorkspaceRequest) => void,
    options: { artifactSplit?: SplitLayoutElement; presentation?: 'workspace' | 'inbox'; select?: (state: ChatWorkspaceState) => ChatWorkspaceConversation }) {
    const select = options.select;
    if (!select) return mountChatWorkspace(root, state, request, { artifactSplit: options.artifactSplit, presentation: options.presentation });
    const conversation = mountChatConversation(root, select(state), request);
    panel = conversation;
    panel.setHeaderHidden?.(Boolean(props.hideHeader));
    return { ...conversation, update: (next: ChatWorkspaceState) => conversation.update(select(next)) };
  }

  function start() {
    const target = root;
    mountChatAttachmentTiles(target, lifetime.signal);
    updateAgentPickerLayout = mountChatAgentPickerLayout(target, lifetime.signal);
    const id = props.conversationId;
    const initialId = id ?? props.workspaceConversationId;
    const openingConversation = initialId ? chat.openConversation(initialId) : undefined;
    let state = snapshot();
    const workspace = mountLive(state, request, {
      presentation: props.inbox ? 'inbox' : 'workspace',
      artifactSplit: props.artifactSplit,
      select: props.focused ? next => conversationSnapshot(next, next.activeId ?? 'focused-chat') : id === undefined ? undefined : next => conversationSnapshot(next, id),
    });
    mountConversationActionMenu(workspace.element, id === undefined && !props.focused ? 'conversation-actions' : 'actions');
    view = {
      ...workspace,
      refresh() {
        state = snapshot();
        workspace.update(state);
        updateConversationActionMenu();
      },
      refreshAgent(conversation) {
        const current = state.sessions.find(session => session.id === conversation.viewId);
        if (!current) return;
        const agent = agentPicker(conversation);
        if (!current.agent && !agent) return;
        state = { ...state, sessions: state.sessions.map(session => session === current ? { ...current, agent } : session) };
        workspace.update(state);
        updateConversationActionMenu();
      },
    };
    if (id === undefined && !props.focused) {
      attachConversationListPrefetch(target);
      target.ownerDocument.defaultView?.addEventListener('keydown', createFromShortcut, { signal: lifetime.signal });
    }
    const initialRead = props.focused ? Promise.all([openingConversation, initializeFocusedChat()]) : id === undefined ? Promise.all([openingConversation, loadCollection()]).then(() => {
      if (!props.inbox && !lifetime.signal.aborted && !initialId && !chat.active && !chat.state.conversations.length && canCreateConversation()) {
        chat.newConversation();
      }
    }) : props.repository.agentIcon
      ? Promise.all([openingConversation, chat.load(false, { history: false })])
      : openingConversation;
    void Promise.allSettled([initialRead, files.initialize(), loadModels()]).then(() => {
      startupPending = false;
      if (!lifetime.signal.aborted) host.ready();
    });
  }

  function update(next: ChatOptions) {
    const previous = props;
    props = next;
    if (props.hideHeader !== previous.hideHeader) {
      panel?.setHeaderHidden?.(Boolean(props.hideHeader));
      updateConversationActionMenu();
    }
    if (props.showConversationInfo !== previous.showConversationInfo) chat.setConversationInfoEnabled(props.showConversationInfo === true);
    if (props.artifactRenderers !== previous.artifactRenderers || props.wikiHref !== previous.wikiHref ||
        props.showConversationInfo !== previous.showConversationInfo || props.openAgentLab !== previous.openAgentLab ||
        props.welcome !== previous.welcome) invalidate();
    const id = props.workspaceConversationId;
    if (id === previous.workspaceConversationId) return;
    if (!view || props.conversationId !== undefined) return;
    if (id && chat.active?.id !== id) void chat.openConversation(id);
    else if (!id && props.inbox && chat.active?.persisted) chat.returnToList();
    else if (!id && props.focused && chat.active?.persisted) chat.newConversation();
  }

  start();
  const timeRefresh = setInterval(() => { timeTick++; if (chat.active?.entries.some(entry => entry.checkpoint?.timestamp)) invalidate(); }, 30_000);

  function dispose() {
    clearInterval(timeRefresh);
    clearTimeout(mentionTimer);
    clearTimeout(actionToastTimer);
    clearTimeout(prefetchTimer);
    pendingPrefetchId = null;
    mentionSearchCache.clear();
    lifetime.abort();
    artifactRenderers.dispose();
    view?.dispose();
    chat.dispose();
  }

  return {
    update, dispose, revealResponseActions,
    snapshotUI: () => ({
      actions: view?.slots?.actions,
      welcomeFooter: view?.slots?.welcomeFooter.parentNode ? view.slots.welcomeFooter : undefined,
      ...ui, renameFormId, queueFeedback: queueFeedback(), attachmentsSending: attachmentsSending(),
      attachmentUploadOpen: attachmentUploadOpen(), visibleGoal: visibleGoal(),
      leaveOpen: chat.state.leaveOpen, messageConfirmationCopy: messageConfirmationCopy(),
      requestRenameClose, saveConversationTitle, decideRenameDiscard, confirmDeleteConversation,
      confirmMessageAction, attachFiles, discardChanges: chat.discardChanges, keepEditing: chat.keepEditing,
      rename: (title: string) => setUI({ renameTitle: title }),
      setRenameInput: (element: HTMLInputElement | null) => { renameInput = element; },
      closeGoal: () => setUI({ goalOpen: false }),
      closeUpload: () => setUI({ attachmentTarget: null }),
    }),
    focus: () => {
      if (view && chat.active) view.focus();
      else root?.focus({ preventScroll: true });
    },
    get requiresLeaveGuard() { return chat.requiresLeaveGuard || Boolean(questionSetPanel?.requiresLeaveGuard); },
    get contextBlocked() { return chat.contextBlocked; },
    requestLeave(proceed: () => void) {
      if (questionSetPanel?.requiresLeaveGuard) questionSetPanel.requestLeave(() => chat.requestWorkspaceLeave(proceed));
      else chat.requestWorkspaceLeave(proceed);
    },
  };
}

export type LiveController = ReturnType<typeof mountLiveChat>;
export type ChatUI = ReturnType<LiveController['snapshotUI']>;
