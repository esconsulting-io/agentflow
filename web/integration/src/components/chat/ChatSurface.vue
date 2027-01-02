<script setup lang="ts">
import { computed, ref, shallowRef, useSlots, watch } from 'vue';
import { useConversationHeader } from './use-conversation-header.js';
import {
  mountChatConversation, mountChatWorkspace,
  type ChatWorkspaceConversation, type ChatWorkspaceRequest, type ChatWorkspaceState, type SplitLayoutElement,
} from '@es-agentflow/acorn-ui-elements';
import { projectRecordedConversation, type RecordedChatConversation, type RecordedChatPart } from '../../lib/live-chat-workspace-view.js';
import type { ChatArtifactRef, ChatEntry } from '../../lib/live-chat.js';

const props = defineProps<{ hideHeader?: boolean; recorded?: RecordedChatConversation; recordedUser?: { label: string; author: string }; part?: RecordedChatPart; canOpenArtifacts?: boolean }>();
const panel = useConversationHeader(props);
const actions = shallowRef<HTMLElement>();
const welcomeFooter = shallowRef<HTMLElement>();
const emit = defineEmits<{ artifact: [reference: ChatArtifactRef, entry: ChatEntry] }>();
const slots = useSlots();
const reviewTargets = shallowRef<{ id: string; anchor: HTMLElement }[]>([]);
const root = ref<HTMLElement | null>(null);
const recorded = computed<ChatWorkspaceConversation | undefined>(() => {
  const saved = props.recorded;
  if (!saved) return;
  const entries = projectRecordedConversation(saved, { part: props.part, canOpenArtifacts: props.canOpenArtifacts });
  if (props.part && !entries.length) return;
  return {
    id: saved.id, title: saved.title, readOnly: true,
    entries: props.recordedUser ? entries.map(entry => entry.kind === 'user-message-item'
      ? { ...entry, value: { ...entry.value, ...props.recordedUser } } : entry) : entries,
  };
});

function openRecordedArtifact(request: ChatWorkspaceRequest) {
  const saved = props.recorded;
  if (!props.canOpenArtifacts || !saved || request.type !== 'timeline-action' ||
    request.conversationId !== saved.id || request.action.actionId !== 'open-artifact') return;
  const { recordId, invocationId } = request.action;
  if (!recordId) return;
  const source = saved.entries.find(entry => (entry.viewId ?? entry.id) + ':' + recordId === invocationId);
  const reference = source?.artifacts?.find(artifact => artifact.id === recordId && artifact.state !== 'error');
  if (source && reference) emit('artifact', reference, source);
}

watch([root, () => recorded.value?.id], ([target, id], _, cleanup) => {
  if (!target || !recorded.value) return;
  const view = mountChatConversation(target, recorded.value, openRecordedArtifact, { presentation: 'transcript' });
  if (props.part) view.element.removeAttribute('aria-label');
  const anchors = new WeakMap<HTMLElement, HTMLElement>();
  const updateReviewTargets = () => {
    if (!Object.keys(slots).some(name => name.startsWith('review:'))) return;
    const entries = view.element.querySelectorAll<HTMLElement & { value?: { id?: string } }>('acorn-main-agent-turn, acorn-tool-call-reader, acorn-user-message-item');
    reviewTargets.value = Array.from(entries).flatMap(entry => {
      const entryId = entry.value?.id;
      if (!entryId || !slots['review:' + entryId] || entry.parentElement?.localName !== 'li') return [];
      let anchor = anchors.get(entry);
      if (!anchor) { anchor = entry.ownerDocument.createElement('div'); anchors.set(entry, anchor); entry.after(anchor); }
      return [{ id: entryId, anchor }];
    });
  };
  const stop = watch(recorded, next => {
    if (!next || next.id !== id) return;
    view.update(next);
    updateReviewTargets();
  }, { immediate: true, flush: 'post' });
  cleanup(() => { stop(); reviewTargets.value = []; view.dispose(); });
}, { flush: 'post' });

function mountLive(
  state: ChatWorkspaceState, request: (intent: ChatWorkspaceRequest) => void,
  options: { artifactSplit?: SplitLayoutElement; presentation?: 'workspace' | 'inbox'; select?: (state: ChatWorkspaceState) => ChatWorkspaceConversation },
) {
  const target = root.value!;
  const select = options.select;
  const conversation = select && mountChatConversation(target, select(state), request);
  panel.value = conversation;
  const view = conversation && select
    ? { ...conversation, update: (next: ChatWorkspaceState) => conversation.update(select(next)) }
    : mountChatWorkspace(target, state, request, options);
  const syncSlots = () => {
    actions.value = view.slots?.actions;
    welcomeFooter.value = view.slots?.welcomeFooter.parentNode ? view.slots.welcomeFooter : undefined;
  };
  syncSlots();
  return {
    ...view,
    update(next: ChatWorkspaceState) { view.update(next); syncSlots(); },
    dispose() {
      if (actions.value === view.slots?.actions) {
        panel.value = actions.value = welcomeFooter.value = undefined;
      }
      view.dispose();
    },
  };
}

defineExpose({ root, mountLive });
</script>

<template>
  <div v-if="!part || recorded" ref="root" :tabindex="recorded ? undefined : -1">
    <Teleport v-if="actions && !hideHeader && $slots.actions" :to="actions">
      <slot name="actions" />
    </Teleport>
    <Teleport v-if="welcomeFooter && $slots['welcome-footer']" :to="welcomeFooter">
      <slot name="welcome-footer" />
    </Teleport>
    <Teleport v-for="target in reviewTargets" :key="target.id" :to="target.anchor"><slot :name="`review:${target.id}`" /></Teleport>
  </div>
</template>
