<script setup lang="ts">
import { onBeforeUnmount, onMounted, shallowRef, watch } from 'vue';
import {
  registerActivityGroup, registerAgentCall, registerAgentErrorItem, registerAgentExchangeItem, registerApprovalHistoryItem,
  registerArtifactResultItem, registerAssistantResponseItem, registerHistoryCompactionItem, registerMainAgentTurn, registerPlan, registerQuestionInteraction,
  registerReasoningItem, registerResponseActions, registerSystemEventItem, registerToolCallReader, registerUserMessageItem,
} from '@esconsulting-io/acorn-ui-elements';
const registrations = {
  'activity-group': registerActivityGroup, 'agent-call': registerAgentCall, 'agent-error-item': registerAgentErrorItem,
  'agent-exchange-item': registerAgentExchangeItem, 'approval-history-item': registerApprovalHistoryItem,
  'artifact-result-item': registerArtifactResultItem, 'assistant-response-item': registerAssistantResponseItem,
  'history-compaction-item': registerHistoryCompactionItem, 'main-agent-turn': registerMainAgentTurn, plan: registerPlan, 'question-interaction': registerQuestionInteraction,
  'reasoning-item': registerReasoningItem, 'response-actions': registerResponseActions, 'system-event-item': registerSystemEventItem,
  'tool-call-reader': registerToolCallReader, 'user-message-item': registerUserMessageItem,
};
const props = defineProps<{ kind: keyof typeof registrations; value: unknown; region?: string }>();
const emit = defineEmits<{ action: [event: CustomEvent<{ invocationId: string; actionId: string }>] }>();
const container = shallowRef<HTMLElement | null>(null), target = shallowRef<(HTMLElement & { value: unknown }) | null>(null);
const request = (event: Event) => emit('action', event as CustomEvent<{ invocationId: string; actionId: string }>);
onMounted(() => {
  registrations[props.kind]();
  const node = document.createElement(`acorn-${props.kind}`) as HTMLElement & { value: unknown };
  node.value = props.value; node.addEventListener('timeline-action-request', request); container.value!.append(node); target.value = node;
});
watch(() => props.value, value => { if (target.value) target.value.value = value; });
onBeforeUnmount(() => { if (target.value) { target.value.removeEventListener('timeline-action-request', request); target.value.value = null; target.value.remove(); } });
</script>
<template><div ref="container" :data-chat-region="region"><Teleport v-if="target && $slots.default" :to="target"><slot /></Teleport></div></template>
