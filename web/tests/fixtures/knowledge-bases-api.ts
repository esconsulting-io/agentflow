export const kbRows = [
  { id: 'alpha', name: 'Alpha handbook', description: 'Policies', group: 'Operations', files: 12, chunks: 100, updatedAt: '2026-01-01T10:00:00Z', status: 'ready', requires_refresh: false, source: 'System', available: true },
  { id: 'beta', name: 'Beta support', description: 'Troubleshooting', group: 'Support', files: 2, chunks: 9, updatedAt: '2026-01-01T09:30:00Z', status: 'processing', requires_refresh: false, source: 'User', available: false },
  { id: 'gamma', name: 'Gamma guide', description: 'Policies', group: 'Operations', files: 2, chunks: 20, updatedAt: '', status: 'failed', requires_refresh: true, source: 'User', available: true },
  { id: 'delta', name: 'Delta archive', description: '', group: '', files: 0, chunks: 0, updatedAt: '2025-12-31T23:30:00-10:00', status: 'completed', requires_refresh: false, source: 'User', available: false },
];
export function deferred() {
  let resolve!: () => void;
  return { promise: new Promise<void>(r => resolve = r), resolve: () => resolve() };
}
export function knowledgeBasesApi() {
  const details = new Map(kbRows.map(row => [row.id, { ...structuredClone(row), chunkSize: 1000, vectorDatabase: 'pgvector', createdAt: '2026-01-01T00:00:00Z', visibility: 'private', agents: ['Support assistant'], processingStats: { totalFiles: 6, totalChunks: 120, averageChunkSize: 420.6 } }]));
  return {
    host: { enabled: true, state: 'ready' },
    records: structuredClone(kbRows),
    catalogs: new Map<string, typeof kbRows>(),
    details,
    files: new Map<string, Record<string, unknown>[]>(kbRows.map(row => [row.id, []])),
    contents: new Map<string, Record<string, unknown>>(kbRows.map(row => [row.id, { chunks: [], total_chunks: 0, page: 1, page_size: 20, total_pages: 0, has_next: false, has_previous: false }])),
    failures: new Map<string, number>(),
    beforeView: async (_view: string, _id: string) => {},
    failure: 0,
    malformed: false,
    beforeRead: async (_scopeId: string) => {},
    calls: [] as { url: URL; method: string }[],
    read(scopeId?: string) { return structuredClone(scopeId && this.catalogs.has(scopeId) ? this.catalogs.get(scopeId)! : this.records); },
  };
}
