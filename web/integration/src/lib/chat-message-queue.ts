import type { ChatAgentChoice, ChatTurnSettings } from './live-chat.js';

export interface QueuedChatMessage {
  id: string;
  text: string;
  createdAt: number;
  agent: ChatAgentChoice;
  settings?: ChatTurnSettings;
  paused: boolean;
  dispatching?: true;
}

export const maxQueuedChatMessages = 25;

export function queuedChatOrder(a: QueuedChatMessage, b: QueuedChatMessage) {
  return a.createdAt - b.createdAt || a.id.localeCompare(b.id);
}

function stringList(value: unknown) {
  return value === undefined || Array.isArray(value) && value.every(item => typeof item === 'string');
}

function modelChoice(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false;
  const model = value as { id?: unknown; reasoningEffort?: unknown };
  return typeof model.id === 'string' && (model.reasoningEffort === undefined || typeof model.reasoningEffort === 'string');
}

function isQueuedChatMessage(value: unknown): value is QueuedChatMessage {
  if (!value || typeof value !== 'object') return false;
  const item = value as Partial<QueuedChatMessage>;
  const { settings } = item;
  if (settings !== undefined && (!settings || typeof settings !== 'object' || Array.isArray(settings) ||
    !stringList(settings.attachmentIds) || !stringList(settings.knowledgeBases) ||
    settings.mentions !== undefined && (!Array.isArray(settings.mentions) ||
      !settings.mentions.every(ref => ref && typeof ref.ref_id === 'string' && typeof ref.ref_system === 'string' && typeof ref.ref_type === 'string')) ||
    settings.turnModel !== undefined && !modelChoice(settings.turnModel) ||
    settings.modelChange !== undefined && (!settings.modelChange || typeof settings.modelChange.text !== 'string' ||
      !modelChoice(settings.modelChange.from) || !modelChoice(settings.modelChange.to)) ||
    settings.responseVariants !== undefined && (!Array.isArray(settings.responseVariants) || settings.responseVariants.length !== 2 ||
      !settings.responseVariants.every(variant => variant && Number.isFinite(variant.temperature))))) return false;
  return typeof item.id === 'string' && Boolean(item.id) && typeof item.text === 'string' &&
    typeof item.createdAt === 'number' && Number.isFinite(new Date(item.createdAt).valueOf()) &&
    typeof item.paused === 'boolean' && (item.dispatching === undefined || item.dispatching === true) &&
    typeof item.agent?.id === 'string' &&
    typeof item.agent.name === 'string' &&
    (Boolean(item.text.trim()) || Array.isArray(item.settings?.attachmentIds) && item.settings.attachmentIds.length > 0);
}

export function chatMessageQueue(scope: string, conversationId: string) {
  const prefix = 'agentflow:standalone-chat-queue:v1:' + encodeURIComponent(scope) + ':' + encodeURIComponent(conversationId) + ':';
  const key = (id: string) => prefix + encodeURIComponent(id);
  const handoff = prefix + 'response-handoff';
  return {
    matches(storageKey: string | null) {
      return storageKey === null || storageKey.startsWith(prefix);
    },
    load(): QueuedChatMessage[] {
      const storage = globalThis.localStorage;
      return Object.keys(storage).filter(storageKey => storageKey.startsWith(prefix)).flatMap(storageKey => {
        try {
          const value: unknown = JSON.parse(storage.getItem(storageKey) ?? 'null');
          return isQueuedChatMessage(value) && storageKey === key(value.id) ? [value] : [];
        } catch {
          return [];
        }
      }).sort(queuedChatOrder);
    },
    save(item: QueuedChatMessage) {
      const settings = item.settings && { ...item.settings };
      if (settings) delete settings.attachments;
      globalThis.localStorage.setItem(key(item.id), JSON.stringify({ ...item, settings }));
    },
    remove(id: string) {
      globalThis.localStorage.removeItem(key(id));
    },
    async dispatch(signal: AbortSignal, action: () => Promise<void>) {
      signal.throwIfAborted();
      const locks = globalThis.navigator?.locks;
      if (!locks) return action();
      await locks.request(prefix, { signal }, async () => {
        let dispatching: Promise<PromiseSettledResult<void>[]> | undefined;
        await locks.request(handoff, { signal }, () => { dispatching = Promise.allSettled([action()]); });
        const result = (await dispatching)?.[0];
        if (result?.status === 'rejected') throw result.reason;
      });
    },
    async interrupt(signal: AbortSignal, action: () => Promise<void>) {
      signal.throwIfAborted();
      const locks = globalThis.navigator?.locks;
      if (!locks) return action();
      await locks.request(handoff, { signal }, action);
    },
  };
}
