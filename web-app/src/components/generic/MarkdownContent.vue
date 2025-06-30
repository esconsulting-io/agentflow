<template>
  <div class="markdown-content">
    <div class="bg-white rounded-xl border border-gray-200 overflow-hidden">
      <!-- Header -->
      <div v-if="shouldShowHeader" class="px-4 py-2 border-b bg-gradient-to-r from-blue-50 to-indigo-50 border-blue-200">
        <div class="flex items-center space-x-2">
          <DocumentTextIcon class="w-4 h-4 flex-shrink-0 text-blue-500" />
          <span class="text-xs font-semibold uppercase tracking-wide text-blue-700">
            {{ title }}
          </span>
        </div>
      </div>
      
      <!-- Markdown Content -->
      <div class="p-4">
        <div v-if="hasValidMarkdownData" class="markdown-display">
          <!-- Rendered Markdown -->
          <div 
            class="prose prose-sm max-w-none"
            v-html="renderedMarkdown"
          ></div>
        </div>
        
        <!-- Empty State -->
        <div v-else class="p-8 text-center">
          <DocumentTextIcon class="w-8 h-8 mx-auto text-gray-400 mb-2" />
          <p class="text-sm text-gray-500">No markdown content available</p>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { UnifiedTimelineEvent } from '@/types/unifiedEvents';
import { DocumentTextIcon } from '@heroicons/vue/24/outline';
import { getMarkedContent } from '@/utils/markdown';

const props = defineProps<{
  event: UnifiedTimelineEvent;
}>();

const markdownData = computed(() => {
  let content = props.event?.content;
  
  // Handle result field from tool responses
  if (content?.result) {
    try {
      content = typeof content.result === 'string' 
        ? JSON.parse(content.result) 
        : content.result;
    } catch (e) {
      // If parsing fails, treat result as raw string (likely markdown)
      content = content.result;
    }
  }
  
  // Handle string content (direct markdown)
  if (typeof content === 'string') {
    return content;
  }
  
  // Handle object content with markdown field
  if (typeof content === 'object' && content !== null) {
    return content.markdown || content.content || content.text || '';
  }
  
  return '';
});

const title = computed(() => props.event?.display_config?.title || 'Markdown');
const shouldShowHeader = computed(() => props.event?.display_config?.show_header !== false);

const hasValidMarkdownData = computed(() => {
  return markdownData.value && markdownData.value.trim().length > 0;
});

const renderedMarkdown = computed(() => {
  if (!hasValidMarkdownData.value) return '';
  return getMarkedContent(markdownData.value);
});
</script>

<style scoped>
.markdown-content {
  @apply w-full;
}

.markdown-display {
  @apply w-full;
}

/* Enhanced prose styling for markdown */
.prose {
  @apply text-gray-700 leading-relaxed;
}

.prose :deep(h1) { 
  @apply text-xl font-bold text-gray-900 mb-4 mt-0 pb-2 border-b border-gray-200;
}

.prose :deep(h2) { 
  @apply text-lg font-semibold text-gray-900 mb-3 mt-6;
}

.prose :deep(h3) { 
  @apply text-base font-semibold text-gray-900 mb-2 mt-4;
}

.prose :deep(h4) { 
  @apply text-sm font-semibold text-gray-900 mb-2 mt-3;
}

.prose :deep(p) { 
  @apply mb-4 leading-relaxed;
}

.prose :deep(ul), .prose :deep(ol) { 
  @apply mb-4 pl-6;
}

.prose :deep(li) { 
  @apply mb-1;
}

.prose :deep(blockquote) {
  @apply border-l-4 border-blue-200 pl-4 italic text-gray-600 my-4;
}

.prose :deep(code:not(.hljs)) { 
  background-color: var(--code-bg-inline);
  color: var(--code-text);
  padding: 0.25rem 0.375rem;
  border-radius: var(--code-radius);
  font-size: var(--text-sm);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
}

.prose :deep(pre) {
  background-color: var(--bg-tertiary);
  border: 1px solid var(--border-primary);
  border-radius: var(--radius-lg);
  padding: var(--space-4);
  font-size: var(--text-sm);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  overflow-x: auto;
  margin: 1rem 0;
}

.prose :deep(pre code) {
  background: transparent;
  padding: 0;
  border-radius: 0;
  font-size: inherit;
}

.prose :deep(table) {
  @apply w-full border-collapse border border-gray-300 my-4;
}

.prose :deep(th) {
  @apply bg-gray-50 border border-gray-300 px-3 py-2 text-left font-semibold;
}

.prose :deep(td) {
  @apply border border-gray-300 px-3 py-2;
}

.prose :deep(a) {
  @apply text-blue-600 hover:text-blue-800 underline;
}

.prose :deep(strong) {
  @apply font-semibold text-gray-900;
}

.prose :deep(em) {
  @apply italic;
}

.prose :deep(hr) {
  @apply border-gray-300 my-6;
}

/* Task list styling */
.prose :deep(input[type="checkbox"]) {
  @apply mr-2;
}

.prose :deep(li:has(input[type="checkbox"])) {
  @apply list-none;
}
</style> 