import {
  WikiSessionChangedError,
  WikiWriteError,
  type WikiCatalog,
  type WikiPage,
  type WikiRepository,
} from './wiki.ts';

function seedPages(): WikiPage[] {
  return [
    {
      path: 'team/overview.md',
      content: '# Team overview\n\nCustomer success coordinates onboarding, escalations, and weekly account reviews.',
      created_at: '2026-11-14T10:00:00Z',
      updated_at: '2026-11-19T15:30:00Z',
    },
    {
      path: 'launch/checklist.md',
      content: '# Launch checklist\n\n- Confirm agent availability in target scopes\n- Review escalation paths\n- Validate starter prompts',
      created_at: '2026-11-16T09:00:00Z',
      updated_at: '2026-11-20T11:10:00Z',
    },
    {
      path: 'support/escalation.md',
      content: '# Escalation handbook\n\nRoute billing and security questions directly to the on-call specialist.',
      created_at: '2026-11-17T13:15:00Z',
      updated_at: '2026-11-21T08:45:00Z',
    },
  ];
}

function matchingSnippet(content: string, needle: string): string {
  const lines = content.split('\n').map(line => line.trim()).filter(Boolean);
  return lines.find(line => line.toLocaleLowerCase().includes(needle)) ?? lines[0] ?? '';
}

export function createDemoWikiRepository(contextKey: string): WikiRepository {
  let alive = true;
  let versionCounter = 0;
  const pages = new Map<string, WikiPage>(seedPages().map(page => [page.path, page]));

  function ensureAlive(signal: AbortSignal) {
    if (!alive) throw new WikiSessionChangedError();
    signal.throwIfAborted();
  }

  function nextTimestamp(previous?: string): string {
    const candidate = new Date(Date.now() + ++versionCounter).toISOString();
    return candidate === previous ? new Date(Date.now() + ++versionCounter + 1000).toISOString() : candidate;
  }

  return {
    key: `demo-wiki:${contextKey}`,
    async list(query, cursor, signal): Promise<WikiCatalog> {
      ensureAlive(signal);
      const needle = query.trim().toLocaleLowerCase();
      const matched = [...pages.values()].filter(page =>
        !needle ||
        page.path.toLocaleLowerCase().includes(needle) ||
        page.content.toLocaleLowerCase().includes(needle));
      const parsed = cursor === null ? 0 : Number(cursor);
      const start = Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : 0;
      const slice = matched.slice(start, start + 25);
      const next = start + slice.length < matched.length ? String(start + slice.length) : null;
      return {
        entries: slice.map(page => ({
          key: page.path,
          path: page.path,
          updated_at: page.updated_at,
          ...(needle ? { snippet: matchingSnippet(page.content, needle) } : {}),
        })),
        nextCursor: next,
      };
    },
    async read(path, signal) {
      ensureAlive(signal);
      const page = pages.get(path);
      return page ? { ...page } : null;
    },
    async save(before, draft, signal) {
      ensureAlive(signal);
      if (!draft.path.trim() || !draft.content.trim()) throw new WikiWriteError('rejected');
      const existing = pages.get(draft.path);
      if (!before) {
        if (existing) throw new WikiWriteError('conflict');
      } else {
        if (before.path !== draft.path) throw new WikiWriteError('rejected');
        if (!existing || existing.updated_at !== before.updated_at) throw new WikiWriteError('conflict');
      }
      const now = nextTimestamp(existing?.updated_at);
      pages.set(draft.path, {
        path: draft.path,
        content: draft.content,
        created_at: before?.created_at ?? now,
        updated_at: now,
      });
    },
    async remove(page, signal) {
      ensureAlive(signal);
      const existing = pages.get(page.path);
      if (!existing) return;
      if (existing.updated_at !== page.updated_at) throw new WikiWriteError('conflict');
      pages.delete(page.path);
    },
    retire() {
      alive = false;
    },
  };
}
