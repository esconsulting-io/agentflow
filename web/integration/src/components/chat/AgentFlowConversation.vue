<script setup lang="ts">
import { computed, shallowRef, toRaw, watch } from 'vue';
import type { Component } from 'vue';
import type { ChatArtifactRenderers } from '../../lib/vue-artifact-renderers.js';
import type { AgentLabSeedRequest, BaseAgentRequest } from '@es-agentflow/sdk';
import type { ChatWorkspaceWelcome, SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import type { ChatRepository, ChatSessionContext } from '../../lib/live-chat.js';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set.js';
import { createSdkChatRepository } from '../../lib/sdk-chat-repository.js';
import type { AgentFlowConversationClient } from '../../lib/sdk-chat-repository.js';
import type { WorkspaceContext } from '../../lib/workspace-scope.js';
import LiveChatSurface from './LiveChatSurface.vue';

type ConversationSource =
  | { client: AgentFlowConversationClient; repository?: never }
  | { repository: ChatRepository; client?: never };

const props = defineProps<ConversationSource & {
  conversationId?: string | null;
  mode?: 'conversation' | 'workspace' | 'inbox' | 'focused';
  hideHeader?: boolean;
  context?: WorkspaceContext;
  artifactSplit?: SplitLayoutElement;
  session?: object;
  showConversationInfo?: boolean;
  questionSets?: ChatQuestionSetContext;
  questionSetRenderer?: Component;
  artifactRenderers?: ChatArtifactRenderers;
  wikiHref?: (path: string) => string;
  responseFormat?: BaseAgentRequest["response_format"];
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  fetch?: typeof fetch;

  sessionContext?: ChatSessionContext;

  defaultAgentId?: string;

  welcome?: ChatWorkspaceWelcome;
}>();
const emit = defineEmits<{ ready: []; 'conversation-change': [id: string | null] }>();

const sdkRepository = shallowRef<ChatRepository>();
const repository = computed(() => props.repository ?? sdkRepository.value);
const surface = shallowRef<InstanceType<typeof LiveChatSurface>>();
const conversationId = computed(() => props.conversationId?.trim() || undefined);
const workspace = computed(() => props.mode === 'workspace' || props.mode === 'inbox');
const focused = computed(() => props.mode === 'focused');
const scopeKey = computed(() => JSON.stringify([
  props.context?.provider.provider_id,
  props.context?.path?.path.map(({ provider, scope_type, scope_id }) => [provider, scope_type, scope_id]),
]));

watch(
  [() => toRaw(props.client), () => props.session ? toRaw(props.session) : undefined, scopeKey, () => props.fetch, () => props.responseFormat],
  ([client, session, , fetch], _previous, onCleanup) => {
    sdkRepository.value = undefined;
    if (!client) return;
    const next = createSdkChatRepository({ client, session: session ?? client, responseFormat: props.responseFormat, context: props.context && { provider: toRaw(props.context.provider), path: toRaw(props.context.path) }, fetch, retryHistory: true });
    sdkRepository.value = next;
    onCleanup(() => next.retire());
  },
  { immediate: true },
);

defineExpose({
  focus: () => surface.value?.focus(),
  get contextBlocked() { return surface.value?.contextBlocked ?? false; },
  get requiresLeaveGuard() { return surface.value?.requiresLeaveGuard ?? false; },
  requestLeave(proceed: () => void) {
    if (surface.value) surface.value.requestWorkspaceLeave(proceed);
    else proceed();
  },
});
</script>

<template>
  <LiveChatSurface
    v-if="repository && (workspace || focused || conversationId)"
    :key="JSON.stringify([repository.key, mode, workspace || focused ? undefined : conversationId])"
    ref="surface"
    :repository="repository"
    :artifact-split="artifactSplit"
    :conversation-id="workspace || focused ? undefined : conversationId"
    :workspace-conversation-id="workspace || focused ? conversationId : undefined"
    :focused="focused"
    :hide-header="hideHeader"
    :inbox="mode === 'inbox'"
    :show-conversation-info="showConversationInfo"
    :question-sets="questionSets"
    :question-set-renderer="questionSetRenderer"
    :artifact-renderers="artifactRenderers"
    :wiki-href="wikiHref"
    :open-agent-lab="openAgentLab"
    :session-context="sessionContext"
    :default-agent-id="defaultAgentId"
    :welcome="welcome"
    @ready="emit('ready')"
    @conversation-change="emit('conversation-change', $event)"
  >
    <template v-if="$slots.actions" #actions><slot name="actions" /></template>
    <template v-if="$slots['welcome-footer']" #welcome-footer><slot name="welcome-footer" /></template>
  </LiveChatSurface>
</template>
