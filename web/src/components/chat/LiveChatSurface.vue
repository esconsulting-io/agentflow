<script setup lang="ts">
import { computed, ref } from 'vue';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AgentFlowConversation } from '@es-agentflow/acorn-ui-agentflow';
import type { ChatRepository, ChatQuestionSetContext } from '@es-agentflow/acorn-ui-agentflow';
import type { SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import '@es-agentflow/acorn-ui-agentflow/styles.css';
import { holdStartupWhile } from '../../composables/startup-readiness';
import ChatQuestionSetArtifact from './ChatQuestionSetArtifact.vue';
import type { AutomationTransport } from '../../artifacts/automation';
import { automationRenderers, siteArtifactRenderers } from '../../artifacts/renderers';

const props=defineProps<{
  repository: ChatRepository & {automation?: AutomationTransport};
  mode?: 'workspace' | 'conversation' | 'focused' | 'inbox';
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  showConversationInfo?: boolean;
}>();
const emit = defineEmits<{ 'conversation-change': [id: string | null] }>();

const renderers=computed(()=>props.repository.automation?automationRenderers(props.repository.automation):siteArtifactRenderers);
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
    :artifact-renderers="renderers"
    @ready="startupPending = false"
    @conversation-change="emit('conversation-change', $event)"
  />
</template>
