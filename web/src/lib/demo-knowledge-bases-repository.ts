import type { WorkspaceContext } from './workspace-scope';
import { contextUrl } from './workspace-scope';
import { parseKnowledgeBases } from './knowledge-bases';
import type { KnowledgeBasesHost, KnowledgeBasesRepository, KnowledgeBaseRecord } from './knowledge-bases';
import type { KnowledgeBaseContentPage, KnowledgeBaseFile } from "./responses/knowledge-bases.ts";

export function createDemoKnowledgeBasesRepository(context: WorkspaceContext, fetcher: typeof fetch = fetch): KnowledgeBasesRepository {
  const url = new URL(contextUrl(new URL('/demo/catalogs/knowledge-bases.json', 'https://preview.invalid'), context), 'https://preview.invalid');
  async function read(view: string, id: string, signal: AbortSignal) {
    const request = new URL(url);request.searchParams.set('view', view);request.searchParams.set('id', id);
    const response = await fetcher(request.pathname + request.search, { signal, cache: 'no-store' });
    if (!response.ok) throw new Error('Could not read knowledge base.');
    const value = await response.json();signal.throwIfAborted();
    const direct = value[view];
    const result = view === 'files' ? Array.isArray(direct) ? direct : direct?.[id] : direct ?? value[`${view}s`]?.[id];
    if (result === undefined) throw new Error('Knowledge base unavailable.');
    return result;
  }
  return {
    mode: 'demo',
    async host(signal) {
      const request = new URL(url);request.searchParams.set('view', 'host');
      const response = await fetcher(request.pathname + request.search, { signal, cache: 'no-store' });
      if (!response.ok) throw new Error('Could not load knowledge base configuration.');
      const value = (await response.json()).host;signal.throwIfAborted();
      if (!value || typeof value.enabled !== 'boolean' || !['ready', 'target-selection', 'provisioning', 'checking-tenant', 'verification-error'].includes(value.state)) throw new Error('Invalid knowledge base configuration.');
      return { enabled: value.enabled, state: value.state } as KnowledgeBasesHost;
    },
    async list({ include_unavailable, signal }) {
      const request = new URL(url);request.searchParams.set('include_unavailable', String(include_unavailable));
      const response = await fetcher(request.pathname + request.search, { signal, cache: 'no-store' });
      if (!response.ok) throw new Error('Could not load knowledge bases.');
      const value = await response.json();signal.throwIfAborted();
      return parseKnowledgeBases(value.records);
    },
    async retrieve(id, signal) {
      const value = await read('detail', id, signal);const summary = parseKnowledgeBases([value])[0]!;
      if (summary.id !== id || !Array.isArray(value.agents) || !value.agents.every((agent: unknown) => typeof agent === 'string') || !['public', 'private'].includes(value.visibility)) throw new Error('Invalid knowledge base details.');
      return { ...summary, chunkSize: value.chunkSize ?? null, vectorDatabase: value.vectorDatabase ?? null, createdAt: value.createdAt ?? null, visibility: value.visibility, agents: [...value.agents], processingStats: value.processingStats ?? null } as KnowledgeBaseRecord;
    },
    async files(id, signal) { const value = await read('files', id, signal);if (!Array.isArray(value)) throw new Error('Invalid files.');return value as KnowledgeBaseFile[]; },
    async content(id, signal) { const value = await read('content', id, signal);if (!value || typeof value !== 'object') throw new Error('Invalid content.');return value as KnowledgeBaseContentPage; },
  };
}
