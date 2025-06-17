<script setup lang="ts">
import { computed } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import type { DisplayConfig } from '@/types/api/universal-types';
import { ChunkStage, ChunkStatus } from '@/types/enums';
import { getMarkedContent } from '../../../utils/markdown';

// --- Props ---
const props = defineProps<{
  event: UnifiedTimelineEvent | null;
  errorMessage: string;
  emptyMessage: string;
}>();

// --- Computed Properties ---
const isStreaming = computed(() => 
  props.event?.status === ChunkStatus.RUNNING || 
  props.event?.stage === ChunkStage.PROGRESS ||
  false
);

const isError = computed(() => 
  props.event?.status === ChunkStatus.FAILED || 
  props.event?.stage === ChunkStage.ERROR ||
  false
);

const rawContent = computed(() => props.event?.content);

const hasValidData = computed(() => {
  if (!props.event) return false;
  if (isError.value) return false;
  return rawContent.value !== null && rawContent.value !== undefined;
});

const displayContent = computed(() => {
  if (!rawContent.value) return '';
  
  if (typeof rawContent.value === 'string') {
    return rawContent.value;
  }
  
  if (typeof rawContent.value === 'object') {
    return JSON.stringify(rawContent.value, null, 2);
  }
  
  return String(rawContent.value);
});

const fallbackContent = computed(() => {
  if (isError.value) {
    // For error content, try to extract error message
    if (typeof rawContent.value === 'string') {
      return rawContent.value;
    }
    if (typeof rawContent.value === 'object' && rawContent.value) {
      const errorObj = rawContent.value as any;
      return errorObj.message || errorObj.error || props.errorMessage;
    }
    return props.errorMessage;
  }
  return props.emptyMessage;
});

// --- DisplayConfig Support ---
const displayConfig = computed((): DisplayConfig | null => {
  return (props.event?.display_config as DisplayConfig) || null;
});

const enhancedTitle = computed(() => {
  return displayConfig.value?.title || null;
});

const enhancedDescription = computed(() => {
  return displayConfig.value?.description || null;
});

const shouldExpand = computed(() => {
  if (displayConfig.value?.expandable !== undefined) {
    return displayConfig.value.expandable;
  }
  return true; // Default behavior
});

const accentColorClass = computed(() => {
  const color = displayConfig.value?.accent_color;
  if (!color) return 'border-gray-200';
  
  const colorMap: Record<string, string> = {
    'blue': 'border-blue-200',
    'green': 'border-green-200', 
    'red': 'border-red-200',
    'yellow': 'border-yellow-200',
    'purple': 'border-purple-200',
    'gray': 'border-gray-200'
  };
  
  return colorMap[color] || 'border-gray-200';
});
</script>

<template>
  <div class="content-display space-y-3">
    <!-- Enhanced Header with DisplayConfig Support -->
    <div v-if="enhancedTitle || enhancedDescription" class="mb-3">
      <h3 v-if="enhancedTitle" class="text-sm font-semibold text-gray-900 mb-1">
        {{ enhancedTitle }}
      </h3>
      <p v-if="enhancedDescription" class="text-xs text-gray-600">
        {{ enhancedDescription }}
      </p>
    </div>
    
    <!-- Main Content with DisplayConfig Enhancement -->
    <div v-if="hasValidData" :class="['content-wrapper', accentColorClass]">
      <slot 
        name="content" 
        :data="displayContent" 
        :is-streaming="isStreaming" 
        :event="event"
        :display-config="displayConfig"
        :should-expand="shouldExpand"
      ></slot>
    </div>
    
    <div 
      v-else-if="isError" 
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

/* DisplayConfig enhancements - subtle and additive only */
.content-wrapper {
  @apply rounded-lg border-l-2 pl-3;
  transition: border-color 0.2s ease;
}

.content-wrapper:hover {
  @apply border-l-4;
}
</style> 