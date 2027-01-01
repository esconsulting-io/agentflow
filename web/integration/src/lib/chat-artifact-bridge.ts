import type { ChatWorkspaceArtifact } from '@es-agentflow/acorn-ui-elements';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

export interface ChatArtifactRendererContext {
  readonly conversationId: string;
  readonly artifact: Readonly<{
    id: string; type: string; title: string; content: unknown; generating: boolean;
    artifactState?: Readonly<Record<string, unknown>>;
  }>;
  readonly headerStatus?: HTMLElement;
  readonly headerActions?: HTMLElement;
  readonly loadFile?: ChatArtifact['loadFile'];
  readonly saveWorkItemDraft?: ChatArtifact['saveWorkItemDraft'];
  readonly resolveFigure?: ChatArtifact['resolveFigure'];
  readonly saveInvitationDraft?: ChatArtifact['saveInvitationDraft'];
  readonly saveEmailDraft?: ChatArtifact['saveEmailDraft'];
  readonly reviewRendererDraft?: ChatArtifact['reviewRendererDraft'];
  readonly reviewResourceDraft?: ChatArtifact['reviewResourceDraft'];
  readonly reviewAgentDraft?: ChatArtifact['reviewAgentDraft'];
  readonly canWrite: boolean;
  readonly close: () => void;
  readonly signal: AbortSignal;
}

interface Binding<T> {
  renderer: T;
  artifactId: string;
  update(context: ChatArtifactRendererContext): void;
  abort: AbortController;
  mount: (body: HTMLElement, actions: HTMLElement, headerStatus?: HTMLElement) => () => void;
  dispose?: () => void;
}

export function createArtifactBridge<T>(
  lookup: (type: string) => T | undefined,
  prepare: (renderer: T, initial: ChatArtifactRendererContext) => {
    update(context: ChatArtifactRendererContext): void;
    mount(element: HTMLElement, actions: HTMLElement, headerStatus?: HTMLElement): () => void;
  },
) {
  const bindings = new Map<string, Binding<T>>();
  let disposed = false;
  const release = (key: string) => {
    const binding = bindings.get(key);
    binding?.abort.abort();
    binding?.dispose?.();
    bindings.delete(key);
  };

  return {
    project(conversationId: string, selection: ChatArtifactSelection | null, canWrite: boolean,
      fallback: ChatWorkspaceArtifact | undefined, close: () => void, slot?: string): ChatWorkspaceArtifact | undefined {
      if (disposed) return fallback;
      const key = slot === undefined ? conversationId : JSON.stringify([conversationId, slot]);
      if (!selection || selection.status !== 'ready' || fallback?.status !== 'ready' || !selection.value) { release(key); return fallback; }
      const type = selection.ref.type;
      const renderer = lookup(type);
      if (!renderer) { release(key); return fallback; }
      const source = selection.value;
      if (source.id !== selection.ref.id || source.type !== type) {
        release(key);
        return { ...fallback, status: 'error', message: 'This artifact could not be verified.', retryable: false };
      }
      let binding = bindings.get(key);
      if (binding && (binding.renderer !== renderer || binding.artifactId !== source.id)) { release(key); binding = undefined; }
      const abort = binding?.abort ?? new AbortController();
      const context: ChatArtifactRendererContext = {
        conversationId,
        artifact: { id: source.id, type, title: source.title, content: source.content, generating: source.generating,
          artifactState: source.artifactState },
        loadFile: source.loadFile,
        saveWorkItemDraft: canWrite ? source.saveWorkItemDraft : undefined,
        resolveFigure: source.resolveFigure,
        saveInvitationDraft: canWrite ? source.saveInvitationDraft : undefined,
        saveEmailDraft: canWrite ? source.saveEmailDraft : undefined,
        reviewRendererDraft: canWrite ? source.reviewRendererDraft : undefined,
        reviewResourceDraft: canWrite ? source.reviewResourceDraft : undefined,
        reviewAgentDraft: canWrite ? source.reviewAgentDraft : undefined,
        canWrite,
        close: () => { if (!abort.signal.aborted) close(); },
        signal: abort.signal,
      };
      if (!binding) {
        const content = prepare(renderer, context);
        const record: Binding<T> = {
          renderer, artifactId: source.id, update: content.update, abort,
          mount(body, actions, headerStatus) {
            let unmount: (() => void) | undefined;
            record.dispose = () => {
              abort.abort();
              unmount?.();
              unmount = undefined;
              if (bindings.get(key) === record) bindings.delete(key);
            };
            try { unmount = content.mount(body, actions, headerStatus); }
            catch { record.dispose(); throw new Error('Couldn’t mount this artifact.'); }
            return record.dispose;
          },
        };
        binding = record;
        bindings.set(key, record);
      } else binding.update(context);
      // Reserving the header would suppress the built-in JSON download for these read-only tables.
      const actionPlacement = slot !== undefined && (type === 'data_dictionary' || type === 'entity_brief') ? undefined : 'header';
      return { ...fallback, body: { kind: 'prepared', actionPlacement, mount: binding.mount } };
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      for (const binding of bindings.values()) { binding.abort.abort(); binding.dispose?.(); }
      bindings.clear();
    },
  };
}
