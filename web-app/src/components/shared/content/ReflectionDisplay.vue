<script setup lang="ts">
import { 
  ExclamationTriangleIcon,
  CheckCircleIcon,
  XCircleIcon,
} from '@heroicons/vue/24/outline';
import type { StreamingStageData } from '../../chat/composables/useChatState';
import type { ReflectionResult } from '../../chat/composables/useToolStateandLogic';
import ContentDisplay from './ContentDisplay.vue';
import { getMarkedContent } from '../../../utils/markdown';

// --- Props ---
const props = defineProps<{
  reflectionData: StreamingStageData | null;
}>();

const getReflectionContent = (data: any, isStreaming: boolean) => {
  if (isStreaming) {
    return {
      raw_critique_text: data,
      raw_refinement_text: '',
      is_adequate: undefined,
      critique: '',
      improvements: [],
      refinement_reasoning: '',
      refined_response: ''
    };
  }
  
  const result = data as ReflectionResult;
  if (!result) {
    return { 
      raw_critique_text: '', raw_refinement_text: '', is_adequate: undefined, 
      critique: '', improvements: [], refinement_reasoning: '', refined_response: '' 
    };
  }

  return {
    is_adequate: result.is_adequate,
    refined_response: result.refined_response || '',
    critique: result.critique || '',
    improvements: result.improvements || [],
    quality_score: result.quality_score,
    refinement_reasoning: result.refinement_reasoning || '',
    raw_critique_text: result.critique || '',
    raw_refinement_text: result.refined_response || ''
  };
};
</script>

<template>
  <ContentDisplay
    class="reflection-content"
    :stage-data="reflectionData"
    error-message="Error in reflection stage"
    empty-message="No reflection content available."
  >
    <template #content="{ data, isStreaming }">
      <!-- Use a v-for hack to create a local variable for the resolved content -->
      <template v-for="displayContent in [getReflectionContent(data, isStreaming)]" :key="0">
        <!-- Structured reflection with is_adequate -->
        <template v-if="typeof displayContent.is_adequate === 'boolean'">
          <div 
            v-if="displayContent.is_adequate === false && displayContent.refined_response" 
            class="mb-2 p-2 bg-yellow-50 border border-yellow-200 rounded-md flex items-center text-yellow-700 text-xs">
            <ExclamationTriangleIcon class="h-4 w-4 mr-2 flex-shrink-0" />
            <span class="font-medium">Response was refined.</span>
          </div>
          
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
          
          <div v-if="displayContent.critique" class="mb-2">
            <strong class="text-xs text-gray-600">Critique:</strong>
            <div v-html="getMarkedContent(displayContent.critique)"></div>
          </div>
          
          <ul 
            v-if="displayContent.improvements.length > 0"
            class="list-disc pl-5 space-y-1 mb-2">
            <strong class="text-xs text-gray-600">Suggested Improvements:</strong>
            <li 
              v-for="(improvement, index) in displayContent.improvements" 
              :key="index"
              v-html="getMarkedContent(improvement)">
            </li>
          </ul>
          
          <div v-if="displayContent.refinement_reasoning" class="mb-2">
            <strong class="text-xs text-gray-600">Refinement Reasoning:</strong>
            <div v-html="getMarkedContent(displayContent.refinement_reasoning)"></div>
          </div>
        </template>
        
        <!-- Raw critique/refinement display -->
        <template v-else-if="displayContent.raw_critique_text || displayContent.raw_refinement_text">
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
    </template>
  </ContentDisplay>
</template>

<style scoped>
/* Ensure markdown content styling matches AgentTimelineDisplay.vue */

pre {
  white-space: pre-wrap;
  word-wrap: break-word;
  overflow-x: auto;
}
</style> 