import type { ChatWorkspaceArtifact, ChatWorkspaceAttachments, ChatWorkspaceRequest } from '@es-agentflow/acorn-ui-elements';
import { chatTurnAgent } from './live-chat.js';
import { chatAttachmentPreview } from './chat-saved-artifact-files.js';
import { localFileThumbnail } from './local-file-thumbnails.js';
import { chatImagePreviewSource } from './chat-file-preview-kind.js';
import type { ChatFilePolicy, ChatFileReceipt, ChatMessageAttachment, ChatRepository, LiveChatConversation } from './live-chat.js';

interface DraftFile {
  localId: string;
  file: File;
  uploadAgentId?: string;
  receipt?: ChatFileReceipt;
  pending: boolean;
  thumbnail?: Blob;
  thumbnailLifetime?: AbortController;
  error?: string;
}

export function createLiveChatFiles(
  repository: ChatRepository,
  signal: AbortSignal,
  changed: () => void,
) {
  const fileApi = repository.files;
  const drafts = new WeakMap<LiveChatConversation, DraftFile[]>();
  const draftVersions = new WeakMap<LiveChatConversation, number>();
  const snapshotCache = new WeakMap<LiveChatConversation, {
    policy: ChatFilePolicy | undefined;
    version: number;
    editable: boolean;
    canAdd: boolean;
    inspected: DraftFile | undefined;
    value: ChatWorkspaceAttachments;
  }>();
  const previews = new WeakMap<LiveChatConversation, { draft: DraftFile; artifact: ChatWorkspaceArtifact }>();
  let policy: ChatFilePolicy | undefined;

  const touch = (conversation: LiveChatConversation) => {
    draftVersions.set(conversation, (draftVersions.get(conversation) ?? 0) + 1);
    changed();
  };

  const list = (conversation: LiveChatConversation) => drafts.get(conversation) ?? [];
  const key = (file: DraftFile) => file.receipt?.id ?? file.localId;
  const canEdit = (conversation: LiveChatConversation) =>
    !signal.aborted && conversation.canSend && !conversation.busy && !conversation.stopping && !conversation.uncertain;
  const canAdd = (conversation: LiveChatConversation) =>
    canEdit(conversation) && list(conversation).length < (policy?.maxCount ?? 0);
  const status = (file: DraftFile) => {
    if (file.pending) return 'pending' as const;
    if (file.error) return 'error' as const;
    if (file.receipt?.status === 'ready') return 'ready' as const;
    return 'unavailable' as const;
  };

  async function initialize() {
    if (!fileApi) return;
    try {
      const accepted = await fileApi.policy(signal);
      if (signal.aborted || !Number.isSafeInteger(accepted.maxCount) || accepted.maxCount < 1 ||
          !Number.isSafeInteger(accepted.maxBytes) || accepted.maxBytes < 1) return;
      policy = accepted;
      changed();
    } catch {

    }
  }

  async function accept(conversation: LiveChatConversation, draft: DraftFile, read: () => Promise<ChatFileReceipt>) {
    draft.pending = true;
    draft.error = undefined;
    const agent = chatTurnAgent(conversation).id;
    const belongs = () => !signal.aborted && chatTurnAgent(conversation).id === agent && list(conversation).includes(draft);
    touch(conversation);
    try {
      const receipt = await read();
      if (belongs()) draft.receipt = receipt;
    } catch {
      if (belongs()) draft.error = draft.receipt ? 'Couldn’t check the file. Try checking again.' : 'The upload could not be confirmed. Remove this attachment to continue.';
    } finally {
      if (belongs()) {
        draft.pending = false;
        touch(conversation);
      }
    }
  }

  function prepare(conversation: LiveChatConversation, files: readonly File[]) {
    if (!policy || !fileApi || !canEdit(conversation)) return;
    const alreadyStaged = list(conversation);
    const capacity = Math.max(0, policy.maxCount - alreadyStaged.length);
    const uploadAgentId = conversation.persisted && !conversation.selectedAgent ? conversation.agentId : undefined;
    const next: DraftFile[] = files.slice(0, capacity).map(file => ({
      localId: crypto.randomUUID(), file, uploadAgentId, pending: false,
      error: file.size > policy!.maxBytes ? 'This file exceeds the workspace upload limit.' : undefined,
    }));
    drafts.set(conversation, [...alreadyStaged, ...next]);
    for (const draft of next) {
      if (draft.error) continue;
      const owner = { agentId: draft.uploadAgentId, conversationId: conversation.persisted ? conversation.id : undefined };
      void accept(conversation, draft, () => fileApi.upload(draft.file, owner, signal));
      const lifetime = new AbortController();
      draft.thumbnailLifetime = lifetime;
      const thumbnailSignal = AbortSignal.any([signal, lifetime.signal]);
      void localFileThumbnail(draft.file, draft.localId, thumbnailSignal).then(thumbnail => {
        if (!thumbnail || thumbnailSignal.aborted || !list(conversation).includes(draft)) return;
        draft.thumbnail = thumbnail;
        touch(conversation);
      }).catch(() => undefined);
    }
    touch(conversation);
  }

  function action(conversation: LiveChatConversation, detail: Extract<ChatWorkspaceRequest, {type:'attachment-action'}>['action']) {
    if (!fileApi || !canEdit(conversation)) return;
    const items = list(conversation);
    const file = items.find(item => key(item) === detail.id);
    if (!file || file.pending) return;
    if (detail.action === 'remove') {
      file.thumbnailLifetime?.abort();
      drafts.set(conversation, items.filter(item => item !== file));
      if (previews.get(conversation)?.draft === file) previews.delete(conversation);
      touch(conversation);
    } else if (detail.action === 'retry' && file.receipt) {
      const id = file.receipt.id;
      void accept(conversation, file, () => fileApi.status(id, file.uploadAgentId, signal));
    }
  }

  function inspect(conversation: LiveChatConversation, id: string) {
    const draft = list(conversation).find(item => key(item) === id);
    if (signal.aborted || !draft || draft.pending) return;
    const name = draft.receipt?.name ?? draft.file.name;
    const artifact = chatAttachmentPreview({ id, name, key: draft.localId }, async () => draft.file);
    previews.set(conversation, { draft, artifact });
    touch(conversation);
  }

  return {
    initialize, prepare, action, inspect, canAdd,
    hasStagedFiles: (conversation: LiveChatConversation) => list(conversation).length > 0,
    preview: (conversation: LiveChatConversation) => previews.get(conversation)?.artifact,
    closePreview(conversation: LiveChatConversation) {
      if (!previews.delete(conversation)) return false;
      touch(conversation);
      return true;
    },
    snapshot(conversation: LiveChatConversation): ChatWorkspaceAttachments | undefined {
      const items = list(conversation);
      if (!policy && !items.length) {
        snapshotCache.delete(conversation);
        return undefined;
      }
      const editable = canEdit(conversation);
      const addable = canAdd(conversation);
      const inspected = previews.get(conversation)?.draft;
      const version = draftVersions.get(conversation) ?? 0;
      const cached = snapshotCache.get(conversation);
      if (cached && cached.policy === policy && cached.version === version &&
          cached.editable === editable && cached.canAdd === addable && cached.inspected === inspected) {
        return cached.value;
      }
      const value: ChatWorkspaceAttachments = {
        canAdd: addable,
        inspectedId: inspected && !inspected.pending ? key(inspected) : undefined,
        items: items.map(item => ({
          file: { id: key(item), name: item.receipt?.name ?? item.file.name, mimeType: item.file.type, image: item.thumbnail },
          status: status(item),
          inspectionAvailable: !item.pending,
          message: item.error ?? item.receipt?.reason ?? (item.receipt?.status === 'processing' ? 'Processing. Check again before sending.' : undefined),
          actions: !editable || item.pending ? [] : item.receipt?.status === 'processing' || item.error && item.receipt ? ['retry', 'remove'] : ['remove'],
        })),
      };
      snapshotCache.set(conversation, { policy, version, editable, canAdd: addable, inspected, value });
      return value;
    },
    accepted(conversation: LiveChatConversation) {
      return list(conversation).flatMap(({ receipt, pending, error, file }): ChatMessageAttachment[] =>
        receipt?.status === 'ready' && !pending && !error
          ? [{ id: receipt.id, name: receipt.name, sizeBytes: receipt.size, mimeType: file.type || undefined, localFile: chatImagePreviewSource(file, receipt.name) ?? file }]
          : [],
      );
    },
    clear(conversation: LiveChatConversation, acceptedIds: readonly string[]) {
      if (!acceptedIds.length) return;
      const inspected = previews.get(conversation)?.draft;
      const remaining = list(conversation).filter(file => {
        if (!file.receipt || !acceptedIds.includes(file.receipt.id)) return true;
        file.thumbnailLifetime?.abort();
        if (inspected === file) previews.delete(conversation);
        return false;
      });
      if (remaining.length) drafts.set(conversation, remaining);
      else drafts.delete(conversation);
      touch(conversation);
    },
  };
}
