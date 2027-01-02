import type { ChatTimelineEntry, ChatWorkspaceConversation } from '@es-agentflow/acorn-ui-elements';
import { chatArtifactIcon } from './icons.js';
import { chatProcessing, type ChatRepository, type ChatSavedCsv, type LiveChatConversation } from './live-chat.js';
import { retryRead } from './read-recovery.js';

export const savedCsvRowId = (id: string) => 'saved-csv:' + id;

export function createSavedCsvFiles(repository: ChatRepository, lifetime: AbortSignal, changed: () => void) {
  const list = repository.files?.listSavedCsv?.bind(repository.files);
  const download = repository.files?.downloadSavedCsv?.bind(repository.files);
  let active: LiveChatConversation | null = null;
  let request: AbortController | undefined;
  let files: readonly ChatSavedCsv[] = [];
  let latestMessage: string | undefined;
  let refresh = true;
  let failed = false;

  function load(conversation: LiveChatConversation) {
    if (!list || !download || request || lifetime.aborted || !conversation.persisted || conversation.loading) return;
    const operation = request = new AbortController();
    const signal = AbortSignal.any([lifetime, operation.signal]);
    refresh = false;
    void retryRead(attempt => list(conversation.id, attempt), signal).then(result => {
      if (signal.aborted) return;
      files = result;
      failed = false;
    }, () => {
      if (signal.aborted) return;
      files = [];
      failed = true;
    }).finally(() => {
      if (request !== operation || signal.aborted) return;
      request = undefined;
      changed();
    });
  }

  function sync(conversation: LiveChatConversation | null) {
    if (active !== conversation) {
      request?.abort();
      request = undefined;
      active = conversation;
      files = [];
      latestMessage = undefined;
      refresh = true;
      failed = false;
    }
    if (!conversation?.persisted || conversation.loading || conversation.revalidating) return;
    if (chatProcessing(conversation)) {
      refresh = true;
      request?.abort();
      request = undefined;
      return;
    }
    const newest = conversation.entries.reduce<string | undefined>((id, entry) => entry.savedMessage ? entry.id : id, undefined);
    if (latestMessage !== newest) refresh = true;
    latestMessage = newest;
    if (refresh) load(conversation);
  }

  return {
    sync,
    items: (conversation: LiveChatConversation) => active === conversation ? files : [],
    retry(conversation: LiveChatConversation) {
      if (active !== conversation || !failed) return false;
      load(conversation);
      changed();
      return true;
    },
    read: download,
    notice(conversation: LiveChatConversation): ChatWorkspaceConversation['notice'] {
      if (conversation !== active || !failed) return undefined;
      return {
        message: request ? 'Loading saved CSV files…' : 'Couldn’t load saved CSV files.',
        recovery: { label: 'Try again', disabled: Boolean(request) },
      };
    },
    rows(conversation: LiveChatConversation, selected?: string): ChatTimelineEntry[] {
      if (conversation !== active) return [];
      return files.map(file => ({
        kind: 'artifact-result-item',
        value: {
          id: savedCsvRowId(file.id), artifactId: file.id, type: 'saved_file', label: file.name, summary: '',
          icon: chatArtifactIcon('saved_file'), presentation: 'inline', state: 'ready', statusLabel: conversation.artifactTypes?.get('saved_file')?.default_status ?? 'Ready', selected: selected === savedCsvRowId(file.id),
          actions: [{ id: 'open-artifact', label: 'Open ' + file.name }],
        },
      }));
    },
  };
}
