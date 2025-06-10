<script setup lang="ts">
import { computed } from 'vue';
import type { StreamingStageData } from '@/components/chat/composables/useChatState';
import type { ThinkingResult } from '@/components/chat/composables/useToolStateandLogic';

// --- Props ---
const props = defineProps<{
  reasoningData: StreamingStageData | null;
}>();

import { getMarkedContent } from '@/utils/markdown';

// --- Computed Properties ---
const isStreaming = computed(() => props.reasoningData?.isStreaming || false);
const streamingContent = computed(() => props.reasoningData?.streamingContent || '');
const finalResult = computed(() => props.reasoningData?.finalResult as ThinkingResult | null);
const hasError = computed(() => props.reasoningData?.isError || false);

const hasValidReasoningData = computed(() => {
  // Valid if we have streaming content or a final result
  return (isStreaming.value && streamingContent.value) || finalResult.value;
});

const displayContent = computed(() => {
  // Show streaming content while streaming
  if (isStreaming.value && streamingContent.value) {
    return {
      thoughts: streamingContent.value,
      summary: '',
      key_insights: [],
      reasoning_steps: []
    };
  }
  
  // Show final result when completed
  if (finalResult.value) {
    return {
      thoughts: finalResult.value.thoughts || '',
      summary: finalResult.value.summary || '',
      key_insights: finalResult.value.key_insights || [],
      reasoning_steps: finalResult.value.reasoning_steps || []
    };
  }
  
  return {
    thoughts: '',
    summary: '',
    key_insights: [],
    reasoning_steps: []
  };
});

const fallbackContent = computed(() => {
  if (hasError.value) {
    return props.reasoningData?.error || 'Error in reasoning stage';
  }
  return 'No reasoning content available.';
});
</script>

<template>
  <!-- EXACT reasoning content structure from AgentTimelineDisplay.vue -->
  <div class="reasoning-content">
    <!-- EXACT structured reasoning display -->
    <template v-if="hasValidReasoningData">
      <!-- EXACT thoughts display -->
      <div 
        v-if="displayContent.thoughts" 
        v-html="getMarkedContent(displayContent.thoughts)" 
        class="mb-2">
      </div>
      
      <!-- EXACT summary display -->
      <div 
        v-if="displayContent.summary" 
        v-html="getMarkedContent('**Summary:** ' + displayContent.summary)" 
        class="mb-2">
      </div>
      
      <!-- EXACT key insights display -->
      <ul 
        v-if="displayContent.key_insights && displayContent.key_insights.length > 0"
        class="list-disc pl-5 space-y-1 mb-2">
        <div class="font-semibold text-xs text-gray-600">Key Insights:</div>
        <li 
          v-for="(insight, index) in displayContent.key_insights" 
          :key="index"
          v-html="getMarkedContent(insight)">
        </li>
      </ul>
      
      <!-- EXACT reasoning steps display -->
      <div v-if="displayContent.reasoning_steps && displayContent.reasoning_steps.length > 0">
        <div class="font-semibold text-xs text-gray-600 mb-1">Reasoning Steps:</div>
        <ul class="list-none pl-0 space-y-2">
          <li 
            v-for="(step, index) in displayContent.reasoning_steps" 
            :key="index" 
            class="relative pl-5 before:absolute before:left-0 before:top-2 before:h-1.5 before:w-1.5 before:rounded-full before:bg-gray-300">
            <div v-html="getMarkedContent(step.step)"></div>
            <div 
              v-if="step.rationale" 
              class="text-xs text-gray-600 pl-2 italic" 
              v-html="getMarkedContent(step.rationale)">
            </div>
          </li>
        </ul>
      </div>
    </template>
    
    <!-- EXACT error handling -->
    <div 
      v-else-if="hasError"
      class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
      {{ fallbackContent }}
    </div>
    
    <!-- EXACT fallback content -->
    <div v-else v-html="getMarkedContent(fallbackContent)">
    </div>
  </div>
</template>

<style scoped>

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 