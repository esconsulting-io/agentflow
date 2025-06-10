<script setup lang="ts">
import { computed } from 'vue';
import { marked } from 'marked';

// --- Type Definitions ---
interface PlanData {
  thoughts?: string;
  plan_steps?: Array<{ description: string; [key: string]: any }>;
  rawContent?: string;
  isError?: boolean;
  errorMessage?: string;
}

// --- Props ---
const props = defineProps<{
  planData: PlanData | null;
}>();

// --- EXACT getMarkedContent function from AgentTimelineDisplay.vue ---
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[PlanningDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

// --- Computed Properties ---
const hasValidPlanData = computed(() => {
  return props.planData && !props.planData.rawContent && !props.planData.isError;
});

const hasError = computed(() => {
  return props.planData?.isError;
});

const fallbackContent = computed(() => {
  const rawContent = props.planData?.rawContent;
  const defaultContent = 'No planning content.';
  return `Raw content: ${rawContent || defaultContent}`;
});
</script>

<template>
  <!-- EXACT planning content structure from AgentTimelineDisplay.vue -->
  <div class="planning-content">
    <!-- EXACT structured plan display -->
    <template v-if="hasValidPlanData">
      <!-- EXACT thoughts display -->
      <div 
        v-if="planData?.thoughts"
        v-html="getMarkedContent(planData.thoughts)"
        class="mb-2">
      </div>
      
      <!-- EXACT plan steps display -->
      <ul 
        v-if="planData?.plan_steps && planData.plan_steps.length > 0"
        class="list-decimal pl-5 space-y-1">
        <li 
          v-for="(step, index) in planData.plan_steps" 
          :key="index"
          v-html="getMarkedContent(step.description || String(step))">
        </li>
      </ul>
    </template>
    
    <!-- EXACT error handling -->
    <div 
      v-else-if="hasError" 
      class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
      Error: {{ planData?.errorMessage }}
      <details v-if="planData?.rawContent" class="mt-1">
        <summary class="cursor-pointer">Show raw error content</summary>
        <pre class="text-xs whitespace-pre-wrap">{{ planData.rawContent }}</pre>
      </details>
    </div>
    
    <!-- EXACT fallback content -->
    <div v-else v-html="getMarkedContent(fallbackContent)">
    </div>
  </div>
</template>

<style scoped>
/* Ensure markdown content styling matches AgentTimelineDisplay.vue */
.planning-content {
  /* Content inherits prose styling from parent StageBlock */
}

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 