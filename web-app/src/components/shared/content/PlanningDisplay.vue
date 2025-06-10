<script setup lang="ts">
import { computed } from 'vue';
import type { StreamingStageData } from '@/components/chat/composables/useChatState';
import type { PlanResult } from '@/components/chat/composables/useToolStateandLogic';

// --- Props ---
const props = defineProps<{
  planData: StreamingStageData | null;
}>();

import { getMarkedContent } from '@/utils/markdown';

// --- Computed Properties ---
const isStreaming = computed(() => props.planData?.isStreaming || false);
const streamingContent = computed(() => props.planData?.streamingContent || '');
const finalResult = computed(() => props.planData?.finalResult as PlanResult | null);
const hasError = computed(() => props.planData?.isError || false);

const hasValidPlanData = computed(() => {
  // Valid if we have streaming content or a final result
  return (isStreaming.value && streamingContent.value) || finalResult.value;
});

const displayContent = computed(() => {
  // Show streaming content while streaming
  if (isStreaming.value && streamingContent.value) {
    return {
      thoughts: streamingContent.value,
      plan_steps: []
    };
  }
  
  // Show final result when completed
  if (finalResult.value) {
    return {
      thoughts: finalResult.value.thoughts || '',
      plan_steps: finalResult.value.plan_steps || []
    };
  }
  
  return { thoughts: '', plan_steps: [] };
});

const fallbackContent = computed(() => {
  if (hasError.value) {
    return props.planData?.error || 'Error in planning stage';
  }
  return 'No planning content available.';
});
</script>

<template>
  <!-- EXACT planning content structure from AgentTimelineDisplay.vue -->
  <div class="planning-content">
    <!-- EXACT structured plan display -->
    <template v-if="hasValidPlanData">
      <!-- EXACT thoughts display -->
      <div 
        v-if="displayContent.thoughts"
        v-html="getMarkedContent(displayContent.thoughts)"
        class="mb-2">
      </div>
      
      <!-- EXACT plan steps display -->
      <ul 
        v-if="displayContent.plan_steps && displayContent.plan_steps.length > 0"
        class="list-decimal pl-5 space-y-1">
        <li 
          v-for="(step, index) in displayContent.plan_steps" 
          :key="index"
          v-html="getMarkedContent(typeof step === 'string' ? step : (step as any).description || String(step))">
        </li>
      </ul>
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