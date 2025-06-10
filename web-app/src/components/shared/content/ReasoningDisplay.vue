<script setup lang="ts">
import { computed } from 'vue';
import { marked } from 'marked';

// --- Type Definitions ---
interface ReasoningData {
  thoughts?: string;
  summary?: string;
  key_insights?: string[];
  reasoning_steps?: Array<{ step: string; rationale?: string; evidence?: string[] }>;
  rawContent?: string;
  isError?: boolean;
  errorMessage?: string;
}

// --- Props ---
const props = defineProps<{
  reasoningData: ReasoningData | null;
}>();

// --- EXACT getMarkedContent function from AgentTimelineDisplay.vue ---
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[ReasoningDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

// --- Computed Properties ---
const hasValidReasoningData = computed(() => {
  return props.reasoningData && !props.reasoningData.rawContent && !props.reasoningData.isError;
});

const hasError = computed(() => {
  return props.reasoningData?.isError;
});

const fallbackContent = computed(() => {
  const rawContent = props.reasoningData?.rawContent;
  const defaultContent = 'No reasoning content.';
  return `Raw content: ${rawContent || defaultContent}`;
});
</script>

<template>
  <!-- EXACT reasoning content structure from AgentTimelineDisplay.vue -->
  <div class="reasoning-content">
    <!-- EXACT structured reasoning display -->
    <template v-if="hasValidReasoningData">
      <!-- EXACT thoughts display -->
      <div 
        v-if="reasoningData?.thoughts" 
        v-html="getMarkedContent(reasoningData.thoughts)" 
        class="mb-2">
      </div>
      
      <!-- EXACT summary display -->
      <div 
        v-if="reasoningData?.summary" 
        v-html="getMarkedContent('**Summary:** ' + reasoningData.summary)" 
        class="mb-2">
      </div>
      
      <!-- EXACT key insights display -->
      <ul 
        v-if="reasoningData?.key_insights && reasoningData.key_insights.length > 0"
        class="list-disc pl-5 space-y-1 mb-2">
        <div class="font-semibold text-xs text-gray-600">Key Insights:</div>
        <li 
          v-for="(insight, index) in reasoningData.key_insights" 
          :key="index"
          v-html="getMarkedContent(insight)">
        </li>
      </ul>
      
      <!-- EXACT reasoning steps display -->
      <div v-if="reasoningData?.reasoning_steps && reasoningData.reasoning_steps.length > 0">
        <div class="font-semibold text-xs text-gray-600 mb-1">Reasoning Steps:</div>
        <ul class="list-none pl-0 space-y-2">
          <li 
            v-for="(step, index) in reasoningData.reasoning_steps" 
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
      Error: {{ reasoningData?.errorMessage }}
      <details v-if="reasoningData?.rawContent" class="mt-1">
        <summary class="cursor-pointer">Show raw error content</summary>
        <pre class="text-xs whitespace-pre-wrap">{{ reasoningData.rawContent }}</pre>
      </details>
    </div>
    
    <!-- EXACT fallback content -->
    <div v-else v-html="getMarkedContent(fallbackContent)">
    </div>
  </div>
</template>

<style scoped>
/* Ensure markdown content styling matches AgentTimelineDisplay.vue */
.reasoning-content {
  /* Content inherits prose styling from parent StageBlock */
}

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 