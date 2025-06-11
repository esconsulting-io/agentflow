<script setup lang="ts">
import type { StreamingStageData } from '../../chat/composables/useChatState';
import type { PlanResult } from '../../chat/composables/useToolStateandLogic';
import ContentDisplay from './ContentDisplay.vue';
import { getMarkedContent } from '../../../utils/markdown';

// --- Props ---
const props = defineProps<{
  planData: StreamingStageData | null;
}>();

const getPlanContent = (data: any, isStreaming: boolean) => {
  if (isStreaming) {
    return { thoughts: data, plan_steps: [] };
  }
  const result = data as PlanResult;
  return {
    thoughts: result.thoughts || '',
    plan_steps: result.plan_steps || [],
  };
};
</script>

<template>
  <ContentDisplay
    class="planning-content"
    :stage-data="planData"
    error-message="Error in planning stage"
    empty-message="No planning content available."
  >
    <template #content="{ data, isStreaming }">
      <div v-if="getPlanContent(data, isStreaming).thoughts"
           v-html="getMarkedContent(getPlanContent(data, isStreaming).thoughts)"
           class="mb-2">
      </div>
      <ul v-if="getPlanContent(data, isStreaming).plan_steps.length > 0"
          class="list-decimal pl-5 space-y-1">
        <li v-for="(step, index) in getPlanContent(data, isStreaming).plan_steps"
            :key="index"
            v-html="getMarkedContent(typeof step === 'string' ? step : (step as any).description || String(step))">
        </li>
      </ul>
    </template>
  </ContentDisplay>
</template>

<style scoped>
pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 