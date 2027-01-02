import type { ChatWorkspaceArtifact } from '@es-agentflow/acorn-ui-elements';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';
import { projectChatArtifact } from './live-chat-workspace-view.js';
import { artifactReadError, artifactLabel, retryRead } from './read-recovery.js';

export interface ArtifactRenderers {
  project(id: string, selection: ChatArtifactSelection | null, canWrite: boolean,
    fallback: ChatWorkspaceArtifact | undefined, close: () => void, slot?: string): ChatWorkspaceArtifact | undefined;
  dispose(): void;
}

export function createArtifactProjector(
  conversationId: string, renderers: ArtifactRenderers,
  read?: (id: string, signal: AbortSignal) => Promise<ChatArtifact>,
) {
  function project(selection: ChatArtifactSelection | null, canWrite: boolean, close: () => void, slot?: string, parents: readonly string[] = []): ChatWorkspaceArtifact | undefined {
    const result = renderers.project(conversationId, selection, canWrite, projectChatArtifact(selection, canWrite, close), close, slot);
    if (result?.status !== 'ready' || result.body.kind !== 'report' || !read) return result;
    const path = [...parents, result.id];
    return { ...result, body: { ...result.body, readError: reason => artifactReadError(reason), async loadArtifact(id, signal) {
      if (path.includes(id)) throw Error('Circular report reference.');
      const value = await retryRead(attempt => read(id, attempt), signal);
      if (signal.aborted || value.id !== id || value.generating) throw Error('Artifact unavailable.');
      const ref = { id, title: value.title, type: value.type, state: 'ready' as const };
      const nested = project({ ref, status: 'ready', value }, false, () => {}, JSON.stringify([...path, id]), path);
      if (nested?.status !== 'ready') throw Error('Artifact unavailable.');
      return { ...nested.body, artifactLabel: artifactLabel(value.type) };
    } } };
  }
  return project;
}
