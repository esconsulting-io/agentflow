import {
  mountChatConversation, mountChatWorkspace,
  type ChatWorkspaceConversation, type ChatWorkspaceRequest, type ChatWorkspaceState, type SplitLayoutElement,
} from '@es-agentflow/acorn-ui-elements';
import type { ChatAttentionKind } from '../../lib/chat-attention.js';
import type { ChatRepository, createLiveChat } from '../../lib/live-chat.js';

const attentionBadges = {
  needs_approval: { label: 'Needs Approval', tone: 'success' },
  needs_reply: { label: 'Needs Reply', tone: 'info' },
  needs_review: { label: 'Needs Review', tone: 'warning' },
} as const satisfies Record<ChatAttentionKind, {label: string; tone: 'success'|'info'|'warning'}>;
export const attentionKinds = Object.keys(attentionBadges) as ChatAttentionKind[];
const inboxFilters = [
  { value: 'all', label: 'All conversations' },
  ...attentionKinds.map(value => ({ value, label: attentionBadges[value].label })),
];

type Request = (intent: ChatWorkspaceRequest) => void;

interface ChatLayout {
  focused?: boolean;
  inbox?: boolean;
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
}

export function composeChatState(
  chat: ReturnType<typeof createLiveChat>,
  { repository, inbox, conversationId, focused }: ChatLayout & { repository: ChatRepository },
  sessions: readonly ChatWorkspaceConversation[],
  agentIcon: (id?: string) => ReturnType<NonNullable<ChatRepository['agentIcon']>>,
  allowCreate: boolean,
  createShortcut: ChatWorkspaceState['createShortcut'],
): ChatWorkspaceState {
  if (focused || conversationId !== undefined) {
    return { scopeKey: repository.key, sessions, activeId: chat.active?.viewId ?? null, items: [] };
  }
  const { nextCursor, loadingMore, loadMoreFailed, status, error } = chat.state;
  const { searching } = chat;
  const searchable = Boolean(repository.searchSavedPage || repository.listSavedConversations);
  return {
    scopeKey: repository.key,
    listTitle: inbox ? 'Inbox' : 'Chats',
    searchPresentation: inbox ? 'default' : 'rail',
    listFilter: inbox && searchable ? {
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
        description: inbox ? conversation.agentName : undefined,
        descriptionIcon: inbox ? agentIcon(conversation.agentId) : undefined,
        running: Boolean(retained?.busy && !retained.entries.some(entry => entry.interaction?.state === 'open')) ||
          conversation.active && conversation.savedReply?.phase !== 'waiting',
        activityLabel: 'Response in progress',
        badge: conversation.attentionStatus ? attentionBadges[conversation.attentionStatus] : undefined,
      };
    }),
    sessions,
    search: searchable,
    listQuery: chat.searchQuery,
    listStatus: searching ? chat.searchStatus : status,
    listLoading: searching ? 'Searching saved chats…' : undefined,
    listError: searching ? 'Couldn’t search saved chats.' : error || undefined,
    listRetryLabel: searching ? 'Retry search' : 'Retry loading conversations',
    allowCreate,
    createShortcut,
    loadMore: searching ? chat.searchMore : nextCursor ? loadingMore ? 'pending' : loadMoreFailed ? 'error' : 'available' : undefined,
  };
}

export function mountTranscript(root: HTMLElement, value: ChatWorkspaceConversation, request: Request) {
  return mountChatConversation(root, value, request, { presentation: 'transcript' });
}

export function mountChatScreen(root: HTMLElement, initial: ChatWorkspaceState, request: Request,
  options: ChatLayout & {
    error?: () => string | undefined | null;
    select?: (state: ChatWorkspaceState) => ChatWorkspaceConversation;
  },
) {
  function conversationSnapshot(state: ChatWorkspaceState, id: string): ChatWorkspaceConversation {
    const error = options.error?.();
    return state.sessions.find(session => session.id === id) ?? {
      id,
      title: options.focused ? 'New conversation' : 'Conversation',
      entries: [],
      readOnly: true,
      notice: error ? { message: error, ...(options.focused && { recovery: { label: 'Retry loading chat agents' } }) } : undefined,
      timelineProgress: error ? undefined : { message: 'Loading conversation…', working: true, centered: true },
    };
  }

  const { conversationId, focused, inbox, artifactSplit } = options;
  const select = options.select ?? (focused
    ? (state: ChatWorkspaceState) => conversationSnapshot(state, state.activeId ?? 'focused-chat')
    : conversationId === undefined ? undefined : (state: ChatWorkspaceState) => conversationSnapshot(state, conversationId));
  if (select) {
    const panel = mountChatConversation(root, select(initial), request);
    return { ...panel, panel, actionSlot: 'actions' as const, update: (state: ChatWorkspaceState) => panel.update(select(state)) };
  }
  const history = mountChatWorkspace(root, initial, request, { artifactSplit, presentation: inbox ? 'inbox' : 'workspace' });
  return { ...history, panel: undefined, actionSlot: 'conversation-actions' as const };
}
