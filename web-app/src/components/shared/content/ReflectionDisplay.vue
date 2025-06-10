<script setup lang="ts">
import { computed } from 'vue';
import { 
  ExclamationTriangleIcon,
  CheckCircleIcon,
  XCircleIcon,
} from '@heroicons/vue/24/outline';
import type { StreamingStageData } from '@/components/chat/composables/useChatState';
import type { ReflectionResult } from '@/components/chat/composables/useToolStateandLogic';

// --- Props ---
const props = defineProps<{
  reflectionData: StreamingStageData | null;
}>();

import { getMarkedContent } from '@/utils/markdown';

// --- Computed Properties ---
const isStreaming = computed(() => props.reflectionData?.isStreaming || false);
const streamingContent = computed(() => props.reflectionData?.streamingContent || '');
const finalResult = computed(() => props.reflectionData?.finalResult as ReflectionResult | null);
const hasError = computed(() => props.reflectionData?.isError || false);

const hasValidReflectionData = computed(() => {
  // Valid if we have streaming content or a final result
  return (isStreaming.value && streamingContent.value) || finalResult.value;
});

const displayContent = computed(() => {
  // Show streaming content while streaming (as raw critique text)
  if (isStreaming.value && streamingContent.value) {
    return {
      raw_critique_text: streamingContent.value,
      raw_refinement_text: '',
      is_adequate: undefined,
      critique: '',
      improvements: [],
      refinement_reasoning: ''
    };
  }
  
  // Show final result when completed
  if (finalResult.value) {
    return {
      is_adequate: finalResult.value.is_adequate,
      refined_response: finalResult.value.refined_response || '',
      critique: finalResult.value.critique || '',
      improvements: finalResult.value.improvements || [],
      quality_score: finalResult.value.quality_score,
      refinement_reasoning: finalResult.value.refinement_reasoning || '',
      raw_critique_text: finalResult.value.critique || '',
      raw_refinement_text: finalResult.value.refined_response || ''
    };
  }
  
  return {
    raw_critique_text: '',
    raw_refinement_text: '',
    is_adequate: undefined,
    critique: '',
    improvements: [],
    refinement_reasoning: ''
  };
});

const hasStructuredReflection = computed(() => {
  return typeof displayContent.value.is_adequate === 'boolean';
});

const hasRawReflection = computed(() => {
  return displayContent.value.raw_critique_text || displayContent.value.raw_refinement_text;
});

const fallbackContent = computed(() => {
  if (hasError.value) {
    return props.reflectionData?.error || 'Error in reflection stage';
  }
  return 'No reflection content available.';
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
          v-if="displayContent.is_adequate === false && displayContent.refined_response" 
          class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700 text-xs">
          <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
          <span class="font-medium">Response was refined.</span>
        </div>
        
        <!-- EXACT adequacy status -->
        <div class="mb-2 flex items-center text-xs font-medium">
          <CheckCircleIcon 
            v-if="displayContent.is_adequate" 
            class="h-4 w-4 mr-1.5 text-green-500 flex-shrink-0" />
          <XCircleIcon 
            v-else 
            class="h-4 w-4 mr-1.5 text-red-500 flex-shrink-0" />
          <span class="text-gray-700">
            {{ displayContent.is_adequate ? 'Response deemed adequate' : 'Response deemed inadequate' }}
          </span>
        </div>
        
        <!-- EXACT critique display -->
        <div v-if="displayContent.critique" class="mb-2">
          <strong class="text-xs text-gray-600">Critique:</strong>
          <div v-html="getMarkedContent(displayContent.critique)"></div>
        </div>
        
        <!-- EXACT improvements display -->
        <ul 
          v-if="displayContent.improvements && displayContent.improvements.length > 0"
          class="list-disc pl-5 space-y-1 mb-2">
          <strong class="text-xs text-gray-600">Suggested Improvements:</strong>
          <li 
            v-for="(improvement, index) in displayContent.improvements" 
            :key="index"
            v-html="getMarkedContent(improvement)">
          </li>
        </ul>
        
        <!-- EXACT refinement reasoning -->
        <div v-if="displayContent.refinement_reasoning" class="mb-2">
          <strong class="text-xs text-gray-600">Refinement Reasoning:</strong>
          <div v-html="getMarkedContent(displayContent.refinement_reasoning)"></div>
        </div>
      </template>
      
      <!-- EXACT raw critique/refinement display -->
      <template v-else-if="hasRawReflection">
        <div v-if="displayContent.raw_critique_text" class="mb-2">
          <strong class="text-xs text-gray-600">Critique:</strong>
          <div v-html="getMarkedContent(displayContent.raw_critique_text)"></div>
        </div>
        <div v-if="displayContent.raw_refinement_text" class="mt-1">
          <strong class="text-xs text-gray-600">Refinement:</strong>
          <div v-html="getMarkedContent(displayContent.raw_refinement_text)"></div>
        </div>
      </template>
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
/* Ensure markdown content styling matches AgentTimelineDisplay.vue */

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 