<script setup lang="ts">
import { computed } from 'vue';
import type { StreamingStageData } from '../../chat/composables/useChatState';
import { getMarkedContent } from '../../../utils/markdown';

// --- Props ---
const props = defineProps<{
  stageData: StreamingStageData | null;
  errorMessage: string;
  emptyMessage: string;
}>();

// --- Computed Properties ---
const isStreaming = computed(() => props.stageData?.isStreaming || false);
const streamingContent = computed(() => props.stageData?.streamingContent || '');
const finalResult = computed(() => props.stageData?.finalResult || null);
const hasError = computed(() => props.stageData?.isError || false);

const hasValidData = computed(() => {
  // Has current streaming content
  if (isStreaming.value && streamingContent.value) {
    return true;
  }
  // Has final result
  if (finalResult.value) {
    return true;
  }
  // Has stage data (even if streaming is completed and finalResult is empty)
  if (props.stageData && !hasError.value) {
    return true;
  }
  return false;
});

const displayContent = computed(() => {
  if (isStreaming.value && streamingContent.value) {
    // For streaming, the content is just the raw text
    return streamingContent.value;
  }
  if (finalResult.value) {
    // For final results, it's the structured object
    return finalResult.value;
  }
  // For completed stages without final result, pass the stage data itself
  return props.stageData;
});

const fallbackContent = computed(() => {
  if (hasError.value) {
    return props.stageData?.error || props.errorMessage;
  }
  return props.emptyMessage;
});
</script>

<template>
  <div class="content-display">
    <template v-if="hasValidData">
      <slot name="content" :data="displayContent" :is-streaming="isStreaming"></slot>
    </template>
    
    <div 
      v-else-if="hasError" 
      class="text-red-500 text-xs p-2 bg-red-50 border border-red-200 rounded">
      {{ fallbackContent }}
    </div>
    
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