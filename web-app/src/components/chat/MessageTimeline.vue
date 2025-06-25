<script setup lang="ts">
import { computed } from 'vue';
import type { Message } from '@/composables/useChatState';
import { getMarkedContent } from '@/utils/markdown';
import UnifiedTimeline from '@/components/shared/timeline/UnifiedTimeline.vue';

// --- Props ---
const props = defineProps<{
  events: any[];
  prettyPrintFn: (data: any) => string;
}>();

// Use UnifiedTimeline for all timeline events - no more displayableEvents!
const unifiedEvents = computed(() => {
  // Get events from the unified timeline system instead of legacy displayableEvents
  return props.events || [];
});
</script>

<template>
  <!-- Use UnifiedTimeline for ALL timeline events -->
  <UnifiedTimeline 
    v-if="unifiedEvents.length > 0"
    :events="unifiedEvents"
  />
</template>

<style scoped>
/* EXACT prose styling preservation from original */
.prose {
  color: #374151;
  line-height: 1.625;
  max-width: none !important;
}

.prose :deep(h1) { 
  font-size: 1.25rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.75rem;
  margin-top: 0;
}

.prose :deep(h2) { 
  font-size: 1.125rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.5rem;
  margin-top: 1rem;
}

.prose :deep(h3) { 
  font-size: 1rem;
  font-weight: 600;
  color: #111827;
  margin-bottom: 0.5rem;
  margin-top: 0.75rem;
}

.prose :deep(p) { 
  margin-bottom: 0.75rem;
  line-height: 1.625;
  color: #374151;
}

.prose :deep(ul), .prose :deep(ol) { 
  margin-bottom: 1rem;
  padding-left: 1.25rem;
}

.prose :deep(li) { 
  margin-bottom: 0.25rem;
  line-height: 1.625;
}

.prose :deep(blockquote) { 
  border-left: 4px solid #d1d5db;
  padding-left: 1rem;
  font-style: italic;
  color: #374151;
  margin: 1rem 0;
}

.prose :deep(code:not(.hljs)) { 
  background-color: var(--code-bg-inline);
  color: var(--code-text);
  padding: 0.125rem 0.375rem;
  border-radius: var(--code-radius);
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
}

.prose :deep(pre.hljs) {
  background-color: var(--code-bg);
  border: 1px solid var(--code-border);
  color: var(--code-text);
  padding: var(--code-padding);
  border-radius: var(--code-radius);
  margin: 1rem 0;
  font-size: var(--code-font-size);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Consolas, "Liberation Mono", Menlo, monospace;
  line-height: var(--code-line-height);
  overflow-x: auto;
  box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px 0 rgba(0, 0, 0, 0.06);
}

.prose :deep(pre.hljs code) {
  background: transparent;
  color: inherit;
  padding: 0;
}

.prose :deep(a) { 
  color: #2563eb;
  transition: color 0.15s ease-in-out;
  text-decoration: underline;
}

.prose :deep(a:hover) { 
  color: #1d4ed8;
}

.prose :deep(strong) { 
  font-weight: 600;
  color: #111827;
}

.prose :deep(em) { 
  font-style: italic;
  color: #374151;
}

/* Enhanced styling for final response text */
.final-response-text {
  margin-top: var(--space-6); /* Add spacing above final response */
}

.final-response-text :deep(p) {
  font-size: var(--text-base); /* Increased from default to 16px */
  line-height: var(--leading-relaxed);
  color: var(--text-primary);
}
</style> 