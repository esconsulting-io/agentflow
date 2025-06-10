<script setup lang="ts">
import { computed } from 'vue';
import { marked } from 'marked';
import { 
  ExclamationTriangleIcon,
  CheckCircleIcon,
  XCircleIcon,
} from '@heroicons/vue/24/outline';

// --- Type Definitions ---
interface ReflectionData {
  is_adequate?: boolean;
  refined_response?: string;
  critique?: string;
  improvements?: string[];
  quality_score?: number;
  refinement_reasoning?: string;
  raw_critique_text?: string;
  raw_refinement_text?: string;
  rawContent?: string;
  isError?: boolean;
  errorMessage?: string;
}

// --- Props ---
const props = defineProps<{
  reflectionData: ReflectionData | null;
}>();

// --- EXACT getMarkedContent function from AgentTimelineDisplay.vue ---
const getMarkedContent = (content: string): string => {
  if (!content || typeof content !== 'string') return '';
  try {
    return marked(content) as string;
  } catch (e) {
    console.error('[ReflectionDisplay] Error rendering markdown:', e);
    return `<p class="text-red-500">Error rendering content.</p>`;
  }
};

// --- Computed Properties ---
const hasValidReflectionData = computed(() => {
  return props.reflectionData && !props.reflectionData.rawContent && !props.reflectionData.isError;
});

const hasError = computed(() => {
  return props.reflectionData?.isError;
});

const hasStructuredReflection = computed(() => {
  return props.reflectionData && typeof props.reflectionData.is_adequate === 'boolean';
});

const hasRawReflection = computed(() => {
  return props.reflectionData && (props.reflectionData.raw_critique_text || props.reflectionData.raw_refinement_text);
});

const fallbackContent = computed(() => {
  const rawContent = props.reflectionData?.rawContent;
  const defaultContent = 'No reflection content.';
  return `Raw content: ${rawContent || defaultContent}`;
});
</script>

<template>
  <!-- EXACT reflection content structure from AgentTimelineDisplay.vue -->
  <div class="reflection-content">
    <!-- EXACT structured reflection display -->
    <template v-if="hasValidReflectionData">
      <!-- EXACT structured reflection with is_adequate -->
      <template v-if="hasStructuredReflection">
        <!-- EXACT inadequate response warning -->
        <div 
          v-if="reflectionData?.is_adequate === false && reflectionData?.refined_response" 
          class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700 text-xs">
          <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
          <span class="font-medium">Response was refined.</span>
        </div>
        
        <!-- EXACT adequacy status -->
        <div class="mb-2 flex items-center text-xs font-medium">
          <CheckCircleIcon 
            v-if="reflectionData?.is_adequate" 
            class="h-4 w-4 mr-1.5 text-green-500 flex-shrink-0" />
          <XCircleIcon 
            v-else 
            class="h-4 w-4 mr-1.5 text-red-500 flex-shrink-0" />
          <span class="text-gray-700">
            {{ reflectionData?.is_adequate ? 'Response deemed adequate' : 'Response deemed inadequate' }}
          </span>
        </div>
        
        <!-- EXACT critique display -->
        <div v-if="reflectionData?.critique" class="mb-2">
          <strong class="text-xs text-gray-600">Critique:</strong>
          <div v-html="getMarkedContent(reflectionData.critique)"></div>
        </div>
        
        <!-- EXACT improvements display -->
        <ul 
          v-if="reflectionData?.improvements && reflectionData.improvements.length > 0"
          class="list-disc pl-5 space-y-1 mb-2">
          <strong class="text-xs text-gray-600">Suggested Improvements:</strong>
          <li 
            v-for="(improvement, index) in reflectionData.improvements" 
            :key="index"
            v-html="getMarkedContent(improvement)">
          </li>
        </ul>
        
        <!-- EXACT refinement reasoning -->
        <div v-if="reflectionData?.refinement_reasoning" class="mb-2">
          <strong class="text-xs text-gray-600">Refinement Reasoning:</strong>
          <div v-html="getMarkedContent(reflectionData.refinement_reasoning)"></div>
        </div>
      </template>
      
      <!-- EXACT raw critique/refinement display -->
      <template v-else-if="hasRawReflection">
        <div v-if="reflectionData?.raw_critique_text" class="mb-2">
          <strong class="text-xs text-gray-600">Critique:</strong>
          <div v-html="getMarkedContent(reflectionData.raw_critique_text)"></div>
        </div>
        <div v-if="reflectionData?.raw_refinement_text" class="mt-1">
          <strong class="text-xs text-gray-600">Refinement:</strong>
          <div v-html="getMarkedContent(reflectionData.raw_refinement_text)"></div>
        </div>
      </template>
    </template>
    
    <!-- EXACT error handling -->
    <div 
      v-else-if="hasError"
      class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
      Error: {{ reflectionData?.errorMessage }}
      <details v-if="reflectionData?.rawContent" class="mt-1">
        <summary class="cursor-pointer">Show raw error content</summary>
        <pre class="text-xs whitespace-pre-wrap">{{ reflectionData.rawContent }}</pre>
      </details>
    </div>
    
    <!-- EXACT fallback content -->
    <div v-else v-html="getMarkedContent(fallbackContent)">
    </div>
  </div>
</template>

<style scoped>
/* Ensure markdown content styling matches AgentTimelineDisplay.vue */
.reflection-content {
  /* Content inherits prose styling from parent StageBlock */
}

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 