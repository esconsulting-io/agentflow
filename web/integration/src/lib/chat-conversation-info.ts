import type { ChatConversationInfoRequest, ChatConversationInfoState } from '@es-agentflow/acorn-ui-elements';
import { retryRead } from './read-recovery.js';

export interface ChatInfoAccess {
  ownerId: string | null;
  ownerName?: string;
  contextUtilization?: number;
}

export interface ChatDiagnostics {
  ownerId: string | null;
  cost: string;
  messages: number;
  toolCalls: number;
  artifacts: number;
  durationSeconds: number;
}

export interface InfoConversation {
  id: string;
  persisted: boolean;
  infoAccess?: ChatInfoAccess;
}

const idle = { status: 'idle' } as const;

function dollars(decimal: string) {
  const negative = decimal.startsWith('-');
  const [whole, fraction = ''] = (negative ? decimal.slice(1) : decimal).split('.');
  let cents = BigInt(whole!) * 100n + BigInt((fraction + '00').slice(0, 2));
  if (Number(fraction[2]) >= 5) cents += 1n;
  const sign = negative && cents > 0n ? '-' : '';
  return sign + '$' + (cents / 100n).toLocaleString('en-US') + '.' + String(cents % 100n).padStart(2, '0');
}

function duration(seconds: number) {
  if (seconds < 60) return seconds + 's';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + 'm ' + seconds % 60 + 's';
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + 'h ' + minutes % 60 + 'm';
  return Math.floor(hours / 24) + 'd ' + hours % 24 + 'h';
}

export function createChatInfoReader(
  read: ((id: string, signal: AbortSignal) => Promise<ChatDiagnostics | null>) | undefined,
  notify: () => void,
  sessionChanged: (reason: unknown) => boolean,
) {
  const unavailable = new WeakSet<InfoConversation>();
  let enabled = false;
  let open: { conversation: InfoConversation; state: ChatConversationInfoState; request?: AbortController } | undefined;

  function eligible(conversation: InfoConversation) {
    return enabled && read && conversation.persisted && conversation.infoAccess && !unavailable.has(conversation);
  }

  function close() {
    const previous = open;
    open = undefined;
    previous?.request?.abort();
    if (previous) notify();
  }

  async function load(conversation: InfoConversation, retain: boolean) {
    const access = conversation.infoAccess;
    if (!access || !eligible(conversation) || !read) return;
    const previous = open?.conversation === conversation ? open : undefined;
    previous?.request?.abort();
    const value = retain && previous && 'value' in previous.state ? previous.state.value : undefined;
    const request = new AbortController();
    const id = conversation.id;
    const current = { conversation, request, state: { status: 'loading', value } as ChatConversationInfoState };
    open = current;
    notify();
    const matches = () => open === current && !request.signal.aborted && conversation.id === id && eligible(conversation);
    try {
      const result = await retryRead(signal => read(id, signal), request.signal);
      if (!matches()) return;
      if (result === null) {
        unavailable.add(conversation);
        close();
        return;
      }
      const { ownerId, cost, durationSeconds, ...counts } = result;
      const owner = ownerId === null ? '—' : (access.ownerId === ownerId && access.ownerName) || 'Unknown owner';
      current.state = {
        status: 'ready',
        value: { ...counts, owner, cost: dollars(cost), span: duration(durationSeconds), contextUtilization: access.contextUtilization },
      };
    } catch (reason) {
      if (matches() && !sessionChanged(reason)) current.state = { status: 'error' };
    } finally {
      if (open === current) notify();
    }
  }

  return {
    setEnabled(value: boolean) {
      if (enabled === value) return;
      enabled = value;
      if (open) close();
      else notify();
    },
    state(conversation: InfoConversation): ChatConversationInfoState | undefined {
      if (eligible(conversation)) return open?.conversation === conversation ? open.state : idle;
    },
    request(conversation: InfoConversation, action: ChatConversationInfoRequest['action']) {
      if (action === 'close') {
        if (open?.conversation === conversation) close();
      } else if (action === 'open' ? !open : open?.conversation === conversation && open.state.status === 'error') {
        void load(conversation, false);
      }
    },
    accepted(conversation: InfoConversation, settled: boolean) {
      if (open?.conversation !== conversation) return;
      if (!eligible(conversation)) close();
      else if (settled) void load(conversation, true);
    },
    close,
  };
}
