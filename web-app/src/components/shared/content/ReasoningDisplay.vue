<script setup lang="ts">
import type { StreamingStageData } from '../../chat/composables/useChatState';
import type { ThinkingResult } from '../../chat/composables/useToolStateandLogic';
import ContentDisplay from './ContentDisplay.vue';
import { getMarkedContent } from '../../../utils/markdown';

// --- Props ---
const props = defineProps<{
  reasoningData: StreamingStageData | null;
}>();

const getReasoningContent = (data: any, isStreaming: boolean) => {
  if (isStreaming) {
    return { thoughts: data, summary: '', key_insights: [], reasoning_steps: [] };
  }
  const result = data as ThinkingResult;
  return {
    thoughts: result.thoughts || '',
    summary: result.summary || '',
    key_insights: result.key_insights || [],
    reasoning_steps: result.reasoning_steps || [],
  };
};
</script>

<template>
  <ContentDisplay
    class="reasoning-content"
    :stage-data="reasoningData"
    error-message="Error in reasoning stage"
    empty-message="No reasoning content available."
  >
    <template #content="{ data, isStreaming }">
      <div v-if="getReasoningContent(data, isStreaming).thoughts"
           v-html="getMarkedContent(getReasoningContent(data, isStreaming).thoughts)"
           class="mb-2">
      </div>
      <div v-if="getReasoningContent(data, isStreaming).summary"
           v-html="getMarkedContent('**Summary:** ' + getReasoningContent(data, isStreaming).summary)"
           class="mb-2">
      </div>
      <ul v-if="getReasoningContent(data, isStreaming).key_insights.length > 0"
          class="list-disc pl-5 space-y-1 mb-2">
        <div class="font-semibold text-xs text-gray-600">Key Insights:</div>
        <li v-for="(insight, index) in getReasoningContent(data, isStreaming).key_insights"
            :key="index"
            v-html="getMarkedContent(insight)">
        </li>
      </ul>
      <div v-if="getReasoningContent(data, isStreaming).reasoning_steps.length > 0">
        <div class="font-semibold text-xs text-gray-600 mb-1">Reasoning Steps:</div>
        <ul class="list-none pl-0 space-y-2">
          <li v-for="(step, index) in getReasoningContent(data, isStreaming).reasoning_steps"
              :key="index"
              class="relative pl-5 before:absolute before:left-0 before:top-2 before:h-1.5 before:w-1.5 before:rounded-full before:bg-gray-300">
            <div v-html="getMarkedContent(step.step)"></div>
            <div v-if="step.rationale"
                 class="text-xs text-gray-600 pl-2 italic"
                 v-html="getMarkedContent(step.rationale)">
            </div>
          </li>
        </ul>
      </div>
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