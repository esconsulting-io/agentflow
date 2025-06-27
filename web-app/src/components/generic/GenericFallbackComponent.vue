<script setup lang="ts">
import { computed } from 'vue'
import { isValidObject } from '@/utils/contentHelpers';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import type { DisplayConfig } from '@/types/api/universal-types';
import { DocumentTextIcon } from '@heroicons/vue/24/outline';

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

// DisplayConfig support - enhances but doesn't change existing behavior
const displayConfig = computed((): DisplayConfig | null => {
  return (props.event?.display_config as DisplayConfig) || null;
});

const content = computed(() => {
  const rawContent = props.event?.content;
  if (typeof rawContent === 'string') {
    return rawContent;
  }
  if (isValidObject(rawContent)) {
    return JSON.stringify(rawContent, null, 2);
  }
  return '';
});

const structuredResult = computed(() => {
  // For fallback, just return the content as-is
  return props.event?.content;
});

const title = computed(() => {
  return displayConfig.value?.title || 'Content';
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
  <div class="generic-fallback-component">
    <!-- Enhanced Header -->
    <div class="flex items-center gap-2 mb-3">
      <DocumentTextIcon class="w-4 h-4 text-gray-500" />
      <span class="font-medium text-gray-900">{{ title }}</span>
    </div>
    
    <!-- Content with DisplayConfig Enhancement -->
    <div :class="['content-wrapper', accentColorClass]">
      <!-- String Content -->
      <div v-if="typeof content === 'string' && content" class="text-gray-700 text-sm">
        {{ content }}
      </div>
      
      <!-- Object Content -->
      <div v-else-if="structuredResult" class="json-display">
        <pre class="json-fallback-content"><code>{{ JSON.stringify(structuredResult, null, 2) }}</code></pre>
      </div>
      
      <!-- Empty Content -->
      <div v-else class="text-gray-500 text-sm italic">
        No content available
      </div>
    </div>
  </div>
</template>

<style scoped>
.generic-fallback-component {
  @apply w-full;
}

.content-wrapper {
  @apply rounded-lg border-l-2 pl-3;
  transition: border-color 0.2s ease;
}

.content-wrapper:hover {
  @apply border-l-4;
}

.json-display pre {
  @apply font-mono text-xs leading-relaxed;
}

.json-display code {
  @apply text-gray-800;
}

.json-fallback-content {
  background-color: var(--bg-tertiary);
  border: 1px solid var(--border-primary);
  border-radius: var(--radius-lg);
  padding: var(--space-3);
  font-size: var(--text-xs);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  overflow-x: auto;
}
</style> 