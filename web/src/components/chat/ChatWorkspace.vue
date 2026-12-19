<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { holdStartupWhile } from '../../composables/startup-readiness';
import { useLazyComponents } from '../../composables/lazy-component';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AcornMainWorkArea, AcornSurfaceHeader, AcornHeading, AcornBox, AcornButton, AcornConversationList, AcornInlineAlert } from '@esconsulting-io/acorn-ui-vue';
import { AcornSplitLayout, type AcornSplitLayoutRef } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import './chat.css';
import type ArtifactAuthoringChatType from './ArtifactAuthoringChat.vue';
import type { ChatArtifactAuthoring } from '../../lib/chat-artifact-authoring';
import type { ChatSkillsAuthoring } from '../../lib/chat-skills-authoring';
import type { SkillsAuthoringContent } from '../../lib/skills-authoring';
import type { ChatRepository } from '../../lib/live-chat';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import LiveAcornChatWorkspace from './LiveAcornChatWorkspace.vue';

const { lazy } = useLazyComponents();
const ArtifactAuthoringChat = lazy(() => import('./ArtifactAuthoringChat.vue'));

const props = defineProps<{
  menuOpen: boolean; artifactAuthoring?: ChatArtifactAuthoring; skillsAuthoring?: ChatSkillsAuthoring; liveRepository?: ChatRepository;
  layout: 'workspace' | 'focused' | 'inbox'; conversationId?: string;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
}>();
const emit = defineEmits<{
  'open-navigation': [button: HTMLButtonElement]; 'create-skill': [content: SkillsAuthoringContent];
  'conversation-change': [id: string | null];
}>();
const authoringRevision = ref(0);
let unsubscribeAuthoring: (() => void) | undefined;
let unsubscribeSkills: (() => void) | undefined;
const authoringView = ref<InstanceType<typeof ArtifactAuthoringChatType> | null>(null);
const liveView = ref<InstanceType<typeof LiveAcornChatWorkspace> | null>(null);
const liveSplit = ref<AcornSplitLayoutRef | null>(null);
const heading = ref<HTMLElement | null>(null);

onMounted(() => {
  unsubscribeAuthoring = props.artifactAuthoring?.subscribe(() => authoringRevision.value++);
  unsubscribeSkills = props.skillsAuthoring?.subscribe(() => authoringRevision.value++);
});

const activeAuthoring = computed(() => {
  void authoringRevision.value;
  return props.skillsAuthoring?.state.intent ? props.skillsAuthoring : props.artifactAuthoring?.state.intent ? props.artifactAuthoring : null;
});
holdStartupWhile(() => Boolean(props.liveRepository && !activeAuthoring.value && !liveSplit.value?.element));

onBeforeUnmount(() => {
  unsubscribeAuthoring?.();
  unsubscribeSkills?.();
});

defineExpose({
  focusHeading: () => activeAuthoring.value ? authoringView.value?.focusHeading?.() : liveView.value ? liveView.value.focusHeading() : heading.value?.focus({ preventScroll: true }),
  get requiresLeaveGuard() { return activeAuthoring.value ? activeAuthoring.value.requiresLeaveGuard : liveView.value?.requiresLeaveGuard ?? false; },
  get contextBlocked() { return activeAuthoring.value ? activeAuthoring.value.contextBlocked : liveView.value?.contextBlocked ?? false; },
  requestWorkspaceLeave(action: () => void) {
    if (activeAuthoring.value) void activeAuthoring.value.requestWorkspaceLeave(action);
    else if (liveView.value) liveView.value.requestWorkspaceLeave(action);
    else action();
  },
});
</script>
<template>
  <ArtifactAuthoringChat v-if="activeAuthoring" :key="activeAuthoring.state.intent!.id" ref="authoringView" :controller="activeAuthoring" :menu-open="menuOpen" @open-navigation="emit('open-navigation', $event)" @create-skill="emit('create-skill', $event)" />
  <AcornSplitLayout v-else-if="liveRepository" :key="liveRepository.key" ref="liveSplit" primary-label="Chat workspace">
    <template #primary>
      <LiveAcornChatWorkspace v-if="liveSplit?.element" ref="liveView" :repository="liveRepository"
        :layout="layout" :conversation-id="conversationId"
        :artifact-split="liveSplit.element" :menu-open="menuOpen" :wiki-href="wikiHref"
        :open-agent-lab="openAgentLab" :question-sets="questionSets" @open-navigation="emit('open-navigation', $event)"
        @conversation-change="emit('conversation-change', $event)" />
    </template>
  </AcornSplitLayout>
  <AcornMainWorkArea v-else width="full" inset="none" class="chat-main acorn-chat-canvas" variant="shell-navigation" landmark="standalone" main-content-scroll="none" :section-navigation-hidden="layout === 'focused'">
    <template #surface-header>
      <AcornSurfaceHeader action-layout="responsive">
        <div slot="heading" class="chat-heading">
          <AcornButton class="agents-mobile-menu" variant="ghost" size="sm">
            <button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation" @click="emit('open-navigation', $event.currentTarget as HTMLButtonElement)"><AppIcon name="navigation.menu" data-acorn-button-icon="start" /></button>
          </AcornButton>
          <AcornHeading size="sm"><h1 id="chat-heading" ref="heading" tabindex="-1">Chat</h1></AcornHeading>
        </div>
      </AcornSurfaceHeader>
    </template>
    <template v-if="layout !== 'focused'" #navigation-header>
      <AcornSurfaceHeader>
        <AcornHeading slot="heading" size="sm"><h2>Chats</h2></AcornHeading>
      </AcornSurfaceHeader>
    </template>
    <template v-if="layout !== 'focused'" #section-navigation>
      <AcornConversationList class="chat-navigation" appearance="compact" :show-search="false" :show-topics="false" :items="[]" :active-conversation-id="null" status="error" error-message="Conversation history is unavailable." />
    </template>
    <template #main-content>
      <AcornBox><AcornInlineAlert tone="info"><div data-acorn-inline-alert-message><p><strong>Chat is unavailable</strong></p></div></AcornInlineAlert></AcornBox>
    </template>
  </AcornMainWorkArea>
</template>
