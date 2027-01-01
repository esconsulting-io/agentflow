import type { ConversationMarker } from './chat-wire/conversation-data.js';

const priorities = ['needs_approval', 'needs_reply', 'needs_review'] as const;
export type ChatAttentionKind = typeof priorities[number];

export interface ChatAttentionMarker {
  id: string;
  kind: ChatAttentionKind;
  version: number;
  artifact?: { id: string; type: string; title: string; subtitle?: string; messageId?: string };
}

export interface ChatAttentionReceipt {
  id: string;
  version: number;
}

export function chatAttentionKind(value: unknown): ChatAttentionKind | null {
  return priorities.find(kind => kind === value) ?? null;
}

export function attentionKind(markers: readonly ChatAttentionMarker[]): ChatAttentionKind | null {
  return priorities.find(kind => markers.some(marker => marker.kind === kind)) ?? null;
}

export function artifactAttention(markers: readonly ChatAttentionMarker[] | undefined, artifactId: string) {
  const matches = markers?.filter(marker => marker.artifact?.id === artifactId);
  return matches?.find(marker => marker.kind === 'needs_approval') ?? matches?.[0];
}

function text(value: unknown) {
  return typeof value === 'string' ? value.trim() : '';
}

export function activeAttentionMarkers(markers: readonly ConversationMarker[], conversationId: string): ChatAttentionMarker[] {
  return markers.filter(marker => marker.conversation_id === conversationId && marker.state === 'active').map(marker => {
    const id = marker.source_id;
    const type = text(marker.value.artifact_type);
    const preview = marker.value.preview as { title?: unknown; subtitle?: unknown } | undefined;
    const artifact = marker.source_type === 'artifact' && marker.kind !== 'needs_reply' && id && type ? {
      id, type,
      title: text(preview?.title) || text(marker.value.title) || text(marker.value.label) || type.replaceAll('_', ' '),
      subtitle: text(preview?.subtitle) || undefined,
      messageId: text(marker.value.source_message_id) || undefined,
    } : undefined;
    return { id: marker.id, kind: marker.kind, version: marker.updated_at.getTime(), artifact };
  });
}
