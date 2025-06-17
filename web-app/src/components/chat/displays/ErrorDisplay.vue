<script setup lang="ts">
import { computed } from 'vue'
import { XCircleIcon } from '@heroicons/vue/24/outline'
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents'
import type { DisplayConfig } from '@/types/api/universal-types';

const props = defineProps<{
  event: UnifiedTimelineEvent
}>()

// Extract error content directly from event.content
const error = computed(() => {
  const content = props.event.content;
  if (typeof content === 'string') {
    return { message: content };
  }
  if (typeof content === 'object' && content !== null) {
    return content as any;
  }
  return { message: 'An error occurred' };
});

const displayConfig = computed((): DisplayConfig | null => {
  return (props.event?.display_config as DisplayConfig) || null;
});

const errorTitle = computed(() => {
  return displayConfig.value?.title || 'Error';
});

const enhancedClasses = computed(() => {
  const baseClasses = 'error-display bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800/50 rounded-lg p-3 text-sm';
  
  if (!displayConfig.value) return baseClasses;
  
  // Add priority-based styling (subtle enhancements)
  let additionalClasses = '';
  if (displayConfig.value.priority === 'high') {
    additionalClasses = ' ring-2 ring-red-300';
  } else if (displayConfig.value.priority === 'low') {
    additionalClasses = ' opacity-75';
  }
  
  return baseClasses + additionalClasses;
});
</script>

<template>
  <div :class="enhancedClasses">
    <div class="bg-red-50 border border-red-200 rounded-lg p-4">
      <div class="flex items-start gap-3">
        <XCircleIcon class="w-5 h-5 text-red-500 flex-shrink-0 mt-0.5" />
        <div class="flex-1">
          <div class="font-medium text-red-900 mb-1">{{ errorTitle }}</div>
          <div class="text-red-700 text-sm">
            {{ error.message || error.error || 'Unknown error occurred' }}
          </div>
          <div v-if="error.details" class="text-red-600 text-xs mt-2">
            {{ error.details }}
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.error-display {
  @apply w-full;
}
</style> 