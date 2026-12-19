<script setup lang="ts">
import { ref } from 'vue';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AgentFlowConversation } from '@esconsulting-io/acorn-ui-agentflow';
import type { ChatRepository, ChatQuestionSetContext } from '@esconsulting-io/acorn-ui-agentflow';
import type { SplitLayoutElement } from '@esconsulting-io/acorn-ui-elements';
import '@esconsulting-io/acorn-ui-agentflow/styles.css';
import { holdStartupWhile } from '../../composables/startup-readiness';
import ChatQuestionSetArtifact from './ChatQuestionSetArtifact.vue';
import { siteArtifactRenderers } from '../../artifacts/project-brief/renderers';

defineProps<{
  repository: ChatRepository;
  mode?: 'workspace' | 'conversation' | 'focused' | 'inbox';
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  showConversationInfo?: boolean;
}>();
const emit = defineEmits<{ 'conversation-change': [id: string | null] }>();

const startupPending = ref(true);
const surface = ref<InstanceType<typeof AgentFlowConversation>>();
holdStartupWhile(() => startupPending.value);

defineExpose({
  focus: () => surface.value?.focus(),
  get requiresLeaveGuard() { return surface.value?.requiresLeaveGuard ?? false; },
  get contextBlocked() { return surface.value?.contextBlocked ?? false; },
  requestWorkspaceLeave(proceed: () => void) {
    if (surface.value) surface.value.requestLeave(proceed);
    else proceed();
  },
});
</script>

<template>
  <AgentFlowConversation
    ref="surface"
    v-bind="$props"
    :mode="mode ?? (conversationId ? 'conversation' : 'workspace')"
    :question-set-renderer="ChatQuestionSetArtifact"
    :artifact-renderers="siteArtifactRenderers"
    @ready="startupPending = false"
    @conversation-change="emit('conversation-change', $event)"
  />
</template>
