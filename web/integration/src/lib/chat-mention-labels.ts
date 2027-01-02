import type { ConversationReference } from './live-chat.js';

export function createChatMentionLabels(
  signal: AbortSignal,
  resolve: (references: readonly ConversationReference[], signal: AbortSignal) => Promise<ReadonlyMap<string, string>>,
) {
  const pending = new Map<string, { reference: ConversationReference; listeners: ((label: string | null) => void)[] }>();
  const labels = new Map<string, { label: string | null; expires: number }>();
  let draining = false;
  signal.addEventListener('abort', () => { pending.clear(); labels.clear(); }, { once: true });

  async function flush() {
    try {
      while (pending.size && !signal.aborted) {
        const batch = [...pending.values()].slice(0, 100);
        const resolved = await resolve(batch.map(entry => entry.reference), signal).catch(() => undefined);
        if (signal.aborted) return;
        for (const { reference, listeners } of batch) {
          pending.delete(reference.id);
          const label = resolved?.get(reference.id) ?? null;
          if (resolved) {
            labels.set(reference.id, { label, expires: Date.now() + 60_000 });
            const oldest = labels.keys().next().value;
            if (labels.size > 500 && oldest !== undefined) labels.delete(oldest);
          }
          for (const publish of listeners) publish(label);
        }
      }
    } finally {
      draining = false;
    }
  }

  return (reference: ConversationReference, publish: (label: string | null) => void) => {
    if (signal.aborted) return;
    const cached = labels.get(reference.id);
    if (cached && cached.expires > Date.now()) {
      publish(cached.label);
      return;
    }
    let entry = pending.get(reference.id);
    if (!entry) pending.set(reference.id, entry = { reference, listeners: [] });
    entry.listeners.push(publish);
    if (!draining) {
      draining = true;
      queueMicrotask(() => void flush());
    }
  };
}
