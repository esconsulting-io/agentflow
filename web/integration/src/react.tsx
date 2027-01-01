import {
  Component, createElement, forwardRef, useEffect, useId, useImperativeHandle,
  useLayoutEffect, useMemo, useRef, useSyncExternalStore,
  useState, type ComponentType, type ReactNode, type RefAttributes,
} from 'react';
import { createPortal } from 'react-dom';
import { mountChatConversation, type ChatWorkspaceRequest, type SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import { mountLiveChat, type ChatOptions, type ChatUI, type LeaveGuard, type LiveController, type QuestionSetProps } from './components/chat/live-controller.js';
import { ChatDialogs } from './components/chat/react-dialogs.js';
import { createArtifactBridge, type ChatArtifactRendererContext } from './lib/chat-artifact-bridge.js';
import { createSdkChatRepository, type AgentFlowConversationClient } from './lib/sdk-chat-repository.js';
import { projectRecordedConversation } from './lib/live-chat-workspace-view.js';
import './components/chat/chat.css';
import './components/chat/chat-csv-artifact-preview.css';
import './components/chat/sent-attachments.css';
import type { AgentLabSeedRequest, BaseAgentRequest } from '@es-agentflow/sdk';
import type { ChatArtifactRef, ChatEntry, ChatRepository } from './lib/live-chat.js';
import type { RecordedChatConversation, RecordedChatPart } from './lib/live-chat-workspace-view.js';
import type { ChatQuestionSetContext } from './lib/chat-question-set.js';
import type { WorkspaceContext } from './lib/workspace-scope.js';
import { AcornInlineAlert } from '@es-agentflow/acorn-ui-react';

export type { ChatRepository, AgentFlowConversationClient, ChatArtifactRendererContext,
  ChatQuestionSetContext, WorkspaceContext, RecordedChatConversation, RecordedChatPart };

export type { LeaveGuard, QuestionSetProps };
export interface AgentFlowConversationHandle extends LeaveGuard {
  focus(): void;
  readonly contextBlocked: boolean;
}
export type ChatArtifactRenderers = Readonly<Record<string, ComponentType<ChatArtifactRendererContext>>>;

interface ConversationOptions {
  actions?: ReactNode;
  welcomeFooter?: ReactNode;
  welcome?: ChatOptions['welcome'];
  hideHeader?: boolean;
  conversationId?: string | null;
  artifactSplit?: SplitLayoutElement;
  showConversationInfo?: boolean;
  questionSets?: ChatQuestionSetContext;
  questionSetRenderer?: ComponentType<QuestionSetProps & RefAttributes<LeaveGuard>>;
  artifactRenderers?: ChatArtifactRenderers;
  wikiHref?: (path: string) => string;
  responseFormat?: BaseAgentRequest["response_format"];
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  onReady?: () => void;
  onConversationChange?: (id: string | null) => void;
}
export type AgentFlowConversationProps = ConversationOptions & (
  | { client: AgentFlowConversationClient; repository?: never }
  | { repository: ChatRepository; client?: never }
) & {
  mode?: 'conversation' | 'workspace' | 'focused' | 'inbox';
  context?: WorkspaceContext;
  session?: object;
  fetch?: typeof fetch;
};

class ArtifactBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  override componentDidUpdate(previous: Readonly<{ children: ReactNode }>) {
    if (this.state.failed && previous.children !== this.props.children) this.setState({ failed: false });
  }
  override render() {
    if (!this.state.failed) return this.props.children;
    return <AcornInlineAlert tone="danger" announcement="assertive">
      <div data-acorn-inline-alert-message="">Couldn’t display this artifact.</div>
    </AcornInlineAlert>;
  }
}

function createOutlet() {
  const entries = new Map<HTMLElement, ReactNode>();

  const containers = new WeakMap<HTMLElement, HTMLElement>();
  let snapshot: ReactNode[] = [];
  const listeners = new Set<() => void>();
  function publish() {
    snapshot = Array.from(entries.values());
    listeners.forEach(listener => listener());
  }
  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  };
  const read = () => snapshot;
  return {
    render(target: HTMLElement, node: ReactNode) {
      let container = containers.get(target);
      if (!container) {
        container = target.ownerDocument.createElement('div');
        container.style.display = 'contents';
        target.append(container);
        containers.set(target, container);
      }
      entries.set(target, createPortal(node, container));
      publish();
    },
    remove(target: HTMLElement) {
      containers.get(target)?.remove();
      containers.delete(target);
      if (entries.delete(target)) publish();
    },
    Outlet: () => useSyncExternalStore(subscribe, read, read),
  };
}

const useCommit = typeof document === 'undefined' ? useEffect : useLayoutEffect;

function scopeKey(context?: WorkspaceContext) {
  return JSON.stringify([context?.provider.provider_id,
    context?.path?.path.map(({ provider, scope_type, scope_id }) => [provider, scope_type, scope_id])]);
}

export const AgentFlowConversation = forwardRef<AgentFlowConversationHandle, AgentFlowConversationProps>(
  function AgentFlowConversation(props, ref) {
    const id = useId();
    const root = useRef<HTMLDivElement>(null);
    const live = useRef<LiveController | null>(null);
    const latest = useRef(props);
    const [ui, setUI] = useState<ChatUI>();
    const outlet = useMemo(createOutlet, []);
    const { client, repository, session, fetch, mode = 'conversation', artifactSplit } = props;
    const selected = props.conversationId?.trim() || undefined;
    const fixedId = mode === 'conversation' ? selected : undefined;
    const scope = scopeKey(props.context);

    useImperativeHandle(ref, () => ({
      focus: () => live.current?.focus(),
      get contextBlocked() { return live.current?.contextBlocked ?? false; },
      get requiresLeaveGuard() { return live.current?.requiresLeaveGuard ?? false; },
      requestLeave(proceed) { if (live.current) live.current.requestLeave(proceed); else proceed(); },
    }), []);

    function options(source: ChatRepository): ChatOptions {
      const { questionSetRenderer: Panel, questionSets, artifactRenderers, showConversationInfo,
        wikiHref, openAgentLab } = latest.current;
      return {
        repository: source, conversationId: fixedId, artifactSplit, showConversationInfo,
        welcome: latest.current.welcome, hideHeader: latest.current.hideHeader,
        wikiHref, openAgentLab, questionSets, artifactRenderers,
        focused: mode === 'focused', inbox: mode === 'inbox',
        workspaceConversationId: mode === 'conversation' ? undefined : selected,
        mountQuestionSet: Panel && ((target, panelProps) => {
          const guard = { current: null as LeaveGuard | null };
          outlet.render(target, <Panel {...panelProps} ref={guard} />);
          return {
            get requiresLeaveGuard() { return guard.current?.requiresLeaveGuard ?? false; },
            requestLeave(proceed) { if (guard.current) guard.current.requestLeave(proceed); else proceed(); },
            dispose() { outlet.remove(target); },
          };
        }),
      };
    }

    const source = useRef<ChatRepository | null>(null);
    useCommit(() => {
      latest.current = props;
      if (source.current) live.current?.update(options(source.current));
    });
    useCommit(() => {
      if (!root.current || (mode === 'conversation' && !fixedId)) return;
      const sdk = client && createSdkChatRepository({
        client, session: session ?? client, responseFormat: latest.current.responseFormat, context: latest.current.context, fetch, retryHistory: true,
      });
      const active = repository ?? sdk!;
      source.current = active;
      const artifactRenderers = createArtifactBridge(type => {
        const registry = latest.current.artifactRenderers;
        return registry && Object.hasOwn(registry, type) ? registry[type] : undefined;
      }, (Renderer, initial) => {
        let context = initial;
        let body: HTMLElement | undefined;
        function render() {
          if (body) outlet.render(body, <ArtifactBoundary><Renderer {...context} /></ArtifactBoundary>);
        }
        return {
          update(next) { context = next; render(); },
          mount(target) {
            body = target;
            render();
            return () => { body = undefined; outlet.remove(target); };
          },
        };
      });
      const controller = mountLiveChat(root.current, options(active), {
        id, artifactRenderers,
        ready: () => latest.current.onReady?.(),
        conversationChange: value => latest.current.onConversationChange?.(value),
        changed: () => setUI(controller.snapshotUI()),
      });
      live.current = controller;
      setUI(controller.snapshotUI());
      return () => {
        live.current = null;
        source.current = null;
        controller.dispose();
        sdk?.retire();
      };
    }, [id, outlet, client, repository, session, fetch, scope, mode, fixedId, artifactSplit, props.responseFormat]);

    if (mode === 'conversation' && !fixedId) return null;
    return <>
      <div ref={root} tabIndex={-1} className="chat-content acorn-chat-conversation"
        data-sending-attachments={ui?.attachmentsSending ? '' : undefined}
        onPointerOver={event => live.current?.revealResponseActions(event.target)}
        onPointerOut={event => live.current?.revealResponseActions(event.relatedTarget)} />
      {ui && <ChatDialogs ui={ui} goal={source.current?.goal} />}
      {ui?.actions && !props.hideHeader && createPortal(props.actions, ui.actions)}
      {ui?.welcomeFooter && createPortal(props.welcomeFooter, ui.welcomeFooter)}
      <outlet.Outlet />
    </>;
  },
);

export interface LiveChatSurfaceProps extends ConversationOptions {
  repository: ChatRepository;
  workspaceConversationId?: string | null;
  focused?: boolean;
  inbox?: boolean;
}
export const LiveChatSurface = forwardRef<AgentFlowConversationHandle, LiveChatSurfaceProps>(
  function LiveChatSurface({ workspaceConversationId, conversationId, focused, inbox, ...props }, ref) {
    const mode = focused ? 'focused' : inbox ? 'inbox' : conversationId ? 'conversation' : 'workspace';
    return createElement(AgentFlowConversation, { ...props, ref, mode, conversationId: conversationId ?? workspaceConversationId });
  },
);

export interface ChatSurfaceProps {
  recorded: RecordedChatConversation;
  recordedUser?: { label: string; author: string };
  part?: RecordedChatPart;
  canOpenArtifacts?: boolean;
  onArtifact?: (reference: ChatArtifactRef, entry: ChatEntry) => void;
  reviews?: Readonly<Record<string, ReactNode>>;
}
export function ChatSurface(props: ChatSurfaceProps) {
  const { recorded, recordedUser, part, canOpenArtifacts, reviews } = props;
  const root = useRef<HTMLDivElement>(null);
  const latest = useRef(props);
  const view = useRef<ReturnType<typeof mountChatConversation> | null>(null);
  const [targets, setTargets] = useState<{ id: string; anchor: HTMLElement }[]>([]);
  const value = useMemo(() => {
    const entries = projectRecordedConversation(recorded, { part, canOpenArtifacts });
    return {
      id: recorded.id, title: recorded.title, readOnly: true,
      entries: recordedUser ? entries.map(entry => entry.kind === 'user-message-item'
        ? { ...entry, value: { ...entry.value, ...recordedUser } } : entry) : entries,
    };
  }, [recorded, recordedUser, part, canOpenArtifacts]);
  const hidden = !!part && !value.entries.length;
  useCommit(() => { latest.current = props; });
  useCommit(() => {
    if (!root.current) return;
    function request(intent: ChatWorkspaceRequest) {
      const { recorded: saved, onArtifact, canOpenArtifacts } = latest.current;
      if (!canOpenArtifacts || intent.type !== 'timeline-action' || intent.conversationId !== saved.id ||
          intent.action.actionId !== 'open-artifact') return;
      const { recordId, invocationId } = intent.action;
      if (!recordId) return;
      const entry = saved.entries.find(item => (item.viewId ?? item.id) + ':' + recordId === invocationId);
      const artifact = entry?.artifacts?.find(item => item.id === recordId && item.state !== 'error');
      if (entry && artifact) onArtifact?.(artifact, entry);
    }
    const mounted = mountChatConversation(root.current, value, request, { presentation: 'transcript' });
    if (part) mounted.element.removeAttribute('aria-label');
    view.current = mounted;
    return () => { view.current = null; mounted.dispose(); };
  }, [value.id, part, hidden]);
  useCommit(() => {
    const mounted = view.current;
    if (!mounted) return;
    mounted.update(value);
    if (!reviews) return;
    const entries = mounted.element.querySelectorAll<HTMLElement & { value?: { id?: string } }>(
      'acorn-main-agent-turn, acorn-tool-call-reader, acorn-user-message-item');
    const next = Array.from(entries).flatMap(entry => {
      const id = entry.value?.id;
      if (!id || !Object.hasOwn(reviews, id) || entry.parentElement?.localName !== 'li') return [];
      const anchor = entry.ownerDocument.createElement('div');
      entry.after(anchor);
      return [{ id, anchor }];
    });
    setTargets(next);
    return () => { for (const { anchor } of next) anchor.remove(); };
  }, [value, reviews, hidden, part]);
  if (hidden) return null;
  return <><div ref={root} />{reviews && targets.map(({ id, anchor }) => createPortal(reviews[id], anchor, id))}</>;
}
