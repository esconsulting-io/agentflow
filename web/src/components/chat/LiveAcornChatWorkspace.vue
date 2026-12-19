<script setup lang="ts">
import { ref } from 'vue';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AcornButton, AcornHeading, AcornMainWorkArea, AcornSurfaceHeader } from '@esconsulting-io/acorn-ui-vue';
import type { SplitLayoutElement } from '@esconsulting-io/acorn-ui-elements';
import type { ChatRepository } from '../../lib/live-chat';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import AppIcon from '../AppIcon.vue';
import LiveChatSurface from './LiveChatSurface.vue';

defineProps<{
  repository: ChatRepository; menuOpen: boolean; artifactSplit: SplitLayoutElement;
  layout: 'workspace' | 'focused' | 'inbox'; conversationId?: string;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
}>();
const emit = defineEmits<{ 'open-navigation': [button: HTMLButtonElement]; 'conversation-change': [id: string | null] }>();
const heading = ref<HTMLElement | null>(null);
const surface = ref<InstanceType<typeof LiveChatSurface> | null>(null);

defineExpose({
  focusHeading: () => {
    if (heading.value?.getClientRects().length) heading.value.focus({ preventScroll: true });
    else surface.value?.focus();
  },
  get requiresLeaveGuard() { return surface.value?.requiresLeaveGuard ?? false; },
  get contextBlocked() { return surface.value?.contextBlocked ?? false; },
  requestWorkspaceLeave(proceed: () => void) {
    if (surface.value) surface.value.requestWorkspaceLeave(proceed);
    else proceed();
  },
});
</script>

<template>
  <AcornMainWorkArea width="full" inset="none" class="chat-main acorn-chat-canvas" variant="shell-navigation" landmark="standalone" main-content-scroll="none" section-navigation-hidden>
    <template #surface-header>
      <AcornSurfaceHeader class="agents-mobile-menu">
        <div slot="heading" class="chat-heading">
          <AcornButton variant="ghost" size="sm">
            <button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation" @click="emit('open-navigation', $event.currentTarget as HTMLButtonElement)">
              <AppIcon name="navigation.menu" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
          <AcornHeading size="sm"><h1 id="chat-heading" ref="heading" tabindex="-1">Chat</h1></AcornHeading>
        </div>
      </AcornSurfaceHeader>
    </template>
    <template #main-content>
      <LiveChatSurface ref="surface" :repository="repository" :artifact-split="artifactSplit"
        :mode="layout" :conversation-id="conversationId"
        :wiki-href="wikiHref" :open-agent-lab="openAgentLab" :question-sets="questionSets" show-conversation-info
        @conversation-change="emit('conversation-change', $event)" />
    </template>
  </AcornMainWorkArea>
</template>
