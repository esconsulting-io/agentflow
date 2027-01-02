<script setup lang="ts">
import { provideBrandFonts } from "../../lib/brand-fonts";
import { onBeforeUnmount, ref } from 'vue';
import { AcornButton, AcornHeading, AcornMainWorkArea, AcornSplitLayout, AcornSurfaceHeader, type AcornSplitLayoutRef } from '@es-agentflow/acorn-ui-vue';
import { createSdkChatRepository, retireSdkChatSession } from '../../lib/sdk-chat-repository';
import { holdStartupWhile } from '../../composables/startup-readiness';
import type { AuthenticatedWorkspace } from '../../lib/types';
import LiveChatSurface from './LiveChatSurface.vue';
import './chat.css';

const props = defineProps<{ workspace: AuthenticatedWorkspace }>();
provideBrandFonts(() => props.workspace.agentflow);
const emit = defineEmits<{ 'sign-out': [] }>();
const repository = createSdkChatRepository({
  client: props.workspace.agentflow, session: props.workspace.agentflow, verifiedTenantRole: 'member', canTestInAgentLab: false,
});
const query = new URLSearchParams(window.location.search), requested = query.get('layout');
const layout = requested === 'focused' || requested === 'inbox' ? requested : 'workspace';
const conversation = ref(layout === 'workspace' ? undefined : query.get('conversation')?.trim() || undefined);
const split = ref<AcornSplitLayoutRef | null>(null);
const surface = ref<InstanceType<typeof LiveChatSurface> | null>(null);
holdStartupWhile(() => !split.value?.element);

function showConversation(id: string | null) {
  if (layout === 'workspace' || (id ?? undefined) === conversation.value) return;
  conversation.value = id ?? undefined;
  const url = new URL(window.location.href);
  if (id) url.searchParams.set('conversation', id);
  else url.searchParams.delete('conversation');
  window.history.replaceState(window.history.state, '', url);
}
function signOut() {
  if (surface.value) surface.value.requestWorkspaceLeave(() => emit('sign-out'));
  else emit('sign-out');
}
onBeforeUnmount(() => {
  repository.retire();
  retireSdkChatSession(props.workspace.agentflow);
});
</script>

<template>
  <AcornSplitLayout ref="split" primary-label="Chat workspace">
    <template #primary>
      <AcornMainWorkArea width="full" inset="none" class="chat-main acorn-chat-canvas" variant="shell-navigation" landmark="standalone" main-content-scroll="none" section-navigation-hidden>
        <template #surface-header>
          <AcornSurfaceHeader>
            <AcornHeading slot="heading" size="sm"><h1>Chat</h1></AcornHeading>
            <div slot="actions">
              <AcornButton variant="ghost" size="sm"><button type="button" @click="signOut">Sign out</button></AcornButton>
            </div>
          </AcornSurfaceHeader>
        </template>
        <template #main-content>
          <LiveChatSurface v-if="split?.element" ref="surface" :repository="repository" :artifact-split="split.element"
            :mode="layout" :conversation-id="conversation" @conversation-change="showConversation" />
        </template>
      </AcornMainWorkArea>
    </template>
  </AcornSplitLayout>
</template>
