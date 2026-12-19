import {
  MemoryCapabilitySessionError,
  MemoryCapabilityWriteError,
  type MemoryCapabilityRepository,
} from './memory-capability.ts';
import {
  MemoryCatalogSessionError,
  type MemoryCatalogRepository,
  type SavedMemory,
} from './memory-catalog.ts';
import { MemoryCreationError, memoryCreationValidation } from './memory-creation.ts';

function seedMemories(): SavedMemory[] {
  return [
    {
      id: '10000000-0000-4000-8000-000000000101',
      kind: 'core',
      content: 'Prefer concise status summaries organized by owner and next action.',
      scope: 'user',
      agent_id: null,
      source_conversation_id: null,
      valid_until: null,
      created_at: '2026-11-15T10:00:00Z',
      updated_at: '2026-11-18T14:30:00Z',
    },
    {
      id: '10000000-0000-4000-8000-000000000102',
      kind: 'archival',
      content: 'Customer success reviews run every Tuesday morning in Eastern Time.',
      scope: 'user',
      agent_id: null,
      source_conversation_id: 'research',
      valid_until: null,
      created_at: '2026-11-17T09:15:00Z',
      updated_at: '2026-11-19T12:00:00Z',
    },
    {
      id: '10000000-0000-4000-8000-000000000103',
      kind: 'archival',
      content: 'Escalate enterprise billing disputes with the invoice number attached.',
      scope: 'agent',
      agent_id: '10000000-0000-4000-8000-000000000002',
      source_conversation_id: null,
      valid_until: null,
      created_at: '2026-11-18T16:45:00Z',
      updated_at: '2026-11-20T09:00:00Z',
    },
  ];
}

export function createDemoMemoryCapabilityRepository(contextKey: string): MemoryCapabilityRepository {
  let alive = true;
  let enabled = true;

  function ensureAlive(signal: AbortSignal) {
    if (!alive) throw new MemoryCapabilitySessionError();
    signal.throwIfAborted();
  }

  return {
    key: `demo-memory-capability:${contextKey}`,
    async read(signal) {
      ensureAlive(signal);
      return enabled;
    },
    async write(before, next, signal) {
      ensureAlive(signal);
      if (before !== enabled) throw new MemoryCapabilityWriteError('conflict');
      enabled = next;
      return enabled;
    },
    retire() {
      alive = false;
    },
  };
}

export function createDemoMemoryCatalogRepository(contextKey: string): MemoryCatalogRepository {
  let alive = true;
  const seeded = seedMemories();
  const order: string[] = seeded.map(item => item.id);
  const store = new Map<string, SavedMemory>(seeded.map(item => [item.id, item]));

  function ensureAlive(signal: AbortSignal) {
    if (!alive) throw new MemoryCatalogSessionError();
    signal.throwIfAborted();
  }

  return {
    key: `demo-memory-catalog:${contextKey}`,
    async list(filter, offset, signal) {
      ensureAlive(signal);
      const matched = order
        .map(id => store.get(id))
        .filter((item): item is SavedMemory => Boolean(item))
        .filter(item =>
          (filter.scope === 'all' || item.scope === 'user') &&
          (filter.kind === null || item.kind === filter.kind))
        .map(item => ({ ...item }));
      const safeOffset = Number.isSafeInteger(offset) && offset >= 0 ? Math.min(offset, matched.length) : 0;
      const limit = 25;
      const memories = matched.slice(safeOffset, safeOffset + limit);
      return {
        memories,
        total: matched.length,
        offset: safeOffset,
        limit,
        nextOffset: safeOffset + memories.length < matched.length ? safeOffset + memories.length : null,
      };
    },
    async read(id, signal) {
      ensureAlive(signal);
      const item = store.get(id);
      return item ? { ...item } : null;
    },
    async create(draft, signal) {
      ensureAlive(signal);
      if (memoryCreationValidation(draft)) throw new MemoryCreationError('not-started');
      const now = new Date().toISOString();
      const created: SavedMemory = {
        id: crypto.randomUUID(),
        kind: draft.kind,
        content: draft.content,
        scope: 'user',
        agent_id: null,
        source_conversation_id: null,
        valid_until: null,
        created_at: now,
        updated_at: now,
      };
      store.set(created.id, created);
      order.unshift(created.id);
      return { receipt: { ...created }, current: { ...created } };
    },
    async remove(before, signal) {
      ensureAlive(signal);
      const current = store.get(before.id);
      if (!current) return { state: 'absent' };
      if (JSON.stringify(current) !== JSON.stringify(before)) {
        return { state: 'changed', memory: { ...current } };
      }
      store.delete(before.id);
      const index = order.indexOf(before.id);
      if (index >= 0) order.splice(index, 1);
      return { state: 'absent' };
    },
    retire() {
      alive = false;
    },
  };
}
